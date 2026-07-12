"""Normalized risk scoring engine (chain-agnostic).

This module owns the 0-100 risk rubric. It consumes a *normalized report
dict* — the structure every chain adapter is expected to populate (see
``adapters/base.py``) — and maps it into a single comparable score so that a
given number means the same thing regardless of which chain produced it.

Phase 1 note: this logic was MOVED here verbatim from
``services/scanner.py`` (the Solana scanner). Its behavior is unchanged;
``services.scanner`` re-imports ``compute_risk`` / ``RiskCheck`` /
``CHECK_FULL_WEIGHTS`` from here so all existing callers and tests keep
working. The engine is intentionally chain-neutral: it reads generic keys
(``mint_info``, ``holders``, ``dexscreener``, ``lp_burn``, ``honeypot`` …)
that an adapter fills in with normalized values. Only the Solana adapter
populates them for real in Phase 1.
"""
from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional

log = logging.getLogger("rugscan.scoring")


@dataclass
class RiskCheck:
    id: str
    label: str
    status: str
    detail: str
    weight: int
    burned_pct: Optional[float] = None
    locked_pct: Optional[float] = None
    unlocked_pct: Optional[float] = None
    locker: Optional[str] = None


# Intended full weight of each scoring dimension *regardless of outcome*. An
# `unknown` check carries weight 0 in the score math (so it neither earns nor
# dilutes), but it still represents a dimension we WANTED to verify. `coverage`
# (F11/F16) divides the weight we actually verified by the full intended weight
# of every dimension we attempted, so a confident 8-check score is
# distinguishable from a thin 3-check one carrying the same number.
CHECK_FULL_WEIGHTS: Dict[str, int] = {
    "mint_authority": 20,
    "freeze_authority": 15,
    "metadata_immutable": 10,
    "top_holders": 15,
    "liquidity": 15,
    "lp_burn": 15,
    "deployer_rep": 5,
    "honeypot": 15,
    "volume_authenticity": 15,
    "bundle_coordination": 15,
}


def compute_risk(report: Dict[str, Any]) -> Dict[str, Any]:
    checks: List[RiskCheck] = []
    mi = report.get("mint_info") or {}
    mint_auth = mi.get("mint_authority")
    freeze_auth = mi.get("freeze_authority")
    checks.append(RiskCheck(
        "mint_authority",
        "Mint Authority Revoked",
        "pass" if mint_auth is None else "fail",
        "Nobody can mint new tokens." if mint_auth is None
        else f"Mint authority is set to {mint_auth}.",
        20))
    checks.append(RiskCheck(
        "freeze_authority",
        "Freeze Authority Revoked",
        "pass" if freeze_auth is None else "fail",
        "Nobody can freeze token transfers." if freeze_auth is None
        else f"Freeze authority is set to {freeze_auth}.",
        15))
    md = report.get("metadata") or {}
    if md.get("exists") and "is_mutable" in md:
        if md["is_mutable"] is False:
            checks.append(RiskCheck("metadata_immutable", "Metadata Immutable",
                                    "pass", "Token metadata cannot be changed.", 10))
        else:
            checks.append(RiskCheck("metadata_immutable", "Metadata Immutable",
                                    "fail", "Metadata is mutable; name/symbol/URI can be changed.", 10))
    else:
        checks.append(RiskCheck("metadata_immutable", "Metadata Immutable",
                                "unknown", "Metadata not found or not parseable.", 0))
    holders = report.get("holders") or []
    try:
        supply = float(mi.get("supply") or 0)
    except Exception:
        supply = 0.0
    top_pct: Optional[float] = None
    if holders and supply > 0:
        top10 = sum(float(h.get("amount", 0) or 0) for h in holders[:10])
        top_pct = top10 / supply * 100.0
    jup = report.get("jupiter") or {}
    audit = (jup.get("audit") or {}) if isinstance(jup, dict) else {}
    if top_pct is None and isinstance(audit.get("topHoldersPercentage"), (int, float)):
        top_pct = float(audit["topHoldersPercentage"])
    if top_pct is None:
        checks.append(RiskCheck("top_holders", "Top Holders Healthy",
                                "unknown", "Holder data unavailable.", 0))
    elif top_pct < 30:
        checks.append(RiskCheck("top_holders", "Top Holders Healthy", "pass",
                                f"Top holders hold {top_pct:.2f}% of supply.", 15))
    elif top_pct < 60:
        checks.append(RiskCheck("top_holders", "Top Holders Healthy", "warn",
                                f"Top holders hold {top_pct:.2f}% (medium concentration).", 15))
    else:
        checks.append(RiskCheck("top_holders", "Top Holders Healthy", "fail",
                                f"Top holders hold {top_pct:.2f}% (very concentrated).", 15))
    dex = report.get("dexscreener") or {}
    liq = float(dex.get("total_liquidity_usd") or 0)
    if liq <= 0 and isinstance(jup.get("liquidity"), (int, float)):
        liq = float(jup.get("liquidity") or 0)
    if liq <= 0:
        checks.append(RiskCheck("liquidity", "Has DEX Liquidity",
                                "fail", "No DEX liquidity found.", 15))
    elif liq < 10_000:
        checks.append(RiskCheck("liquidity", "Has DEX Liquidity",
                                "fail", f"Very low liquidity: ${liq:,.0f}.", 15))
    elif liq < 100_000:
        checks.append(RiskCheck("liquidity", "Has DEX Liquidity",
                                "warn", f"Low liquidity: ${liq:,.0f}.", 15))
    else:
        checks.append(RiskCheck("liquidity", "Has DEX Liquidity",
                                "pass", f"Healthy liquidity: ${liq:,.0f}.", 15))
    # Liquidity Burn/Lock — fixed weight 15 so the denominator is stable.
    lp_data = report.get("lp_burn") or {}
    if lp_data.get("available"):
        burned = float(lp_data.get("burned_pct") or 0)
        locked = float(lp_data.get("locked_pct") or 0)
        locker = lp_data.get("locker")
        detail = lp_data.get("detail", "")
        if burned >= 90:
            lp_status = "pass"
        elif locked >= 80:
            lp_status = "warn"
        else:
            lp_status = "fail"
        checks.append(RiskCheck(
            "lp_burn", "Liquidity Burn/Lock", lp_status,
            detail, 15,
            burned_pct=burned, locked_pct=locked,
            unlocked_pct=float(lp_data.get("unlocked_pct") or 0),
            locker=locker))
    else:
        # F10: a genuinely unverifiable LP status earns ZERO credit (neutral),
        # not half. "Unverified" must not read as "partially locked" — that
        # would softly inflate the score on exactly the dimension rugs exploit.
        # Weight 0 keeps it out of the numerator; `coverage` below records that
        # this dimension went unverified so a thin score is distinguishable.
        checks.append(RiskCheck(
            "lp_burn", "Liquidity Burn/Lock", "unknown",
            "Unable to verify LP burn/lock — treated as unverified (no credit).", 0))
    deployer = report.get("deployer") or {}
    history = report.get("deployer_history") or {}
    init_hits = (history or {}).get("initialize_mint_in_sample", 0) or 0
    dev_mints = audit.get("devMints")
    if not deployer.get("deployer") and dev_mints is None:
        checks.append(RiskCheck("deployer_rep", "Deployer Reputation",
                                "unknown", "Deployer not detected.", 0))
    else:
        flagged_high = ((isinstance(dev_mints, (int, float)) and dev_mints >= 5)
                        or init_hits >= 2)
        flagged_low = ((isinstance(dev_mints, (int, float)) and 2 <= dev_mints < 5)
                       or init_hits == 1)
        if flagged_high:
            checks.append(RiskCheck(
                "deployer_rep", "Deployer Reputation", "fail",
                f"Deployer launched many tokens (devMints={dev_mints}, recent={init_hits}).",
                5))
        elif flagged_low:
            checks.append(RiskCheck(
                "deployer_rep", "Deployer Reputation", "warn",
                f"Deployer launched a few tokens (devMints={dev_mints}, recent={init_hits}).",
                5))
        else:
            checks.append(RiskCheck(
                "deployer_rep", "Deployer Reputation", "pass",
                f"No suspicious deployer pattern (devMints={dev_mints}, recent={init_hits}).",
                5))

    # Honeypot check (Jupiter quote simulation + heuristics).
    # Fixed weight 15 so the score's denominator stays stable regardless of
    # outcome — pass earns full credit, warn half, fail zero.
    honeypot = report.get("honeypot") or {}
    if honeypot:
        try:
            from services.honeypot import honeypot_check_payload
            hp_payload = honeypot_check_payload(honeypot)
            hp_status = hp_payload["status"]
            checks.append(RiskCheck(
                "honeypot", "Honeypot Check", hp_status,
                hp_payload["detail"],
                0 if hp_status == "unknown" else 15))
        except Exception as e:
            log.warning("honeypot check payload failed: %s", e)

    # Volume Authenticity (F3 PR-A) — wash-trade detector. Inverse of every
    # other check: a high VA score means MORE wash, not better health.
    #   organic     -> pass  (full credit)
    #   suspicious  -> warn  (half credit)
    #   likely_wash -> fail  (no credit)
    #   unknown / low confidence -> warn (half credit) — see PR description
    # Fixed weight 15 (same as Liquidity, Honeypot, Bundle).
    va = report.get("volume_authenticity") or {}
    if va.get("ok"):
        band = (va.get("band") or "").lower()
        score_val = va.get("score")
        confidence = (va.get("confidence") or "").lower()
        sample = va.get("sample") or {}
        swaps = sample.get("swaps_inspected")
        signers = sample.get("unique_signers")
        sample_str = (f" ({swaps} swaps, {signers} unique signers)"
                      if swaps is not None and signers is not None else "")
        if band == "organic":
            va_status = "pass"
            va_detail = f"Organic trading pattern: VA {score_val}/100{sample_str}."
        elif band == "suspicious":
            va_status = "warn"
            va_detail = f"Suspicious wash signals: VA {score_val}/100{sample_str}."
        elif band == "likely_wash":
            va_status = "fail"
            va_detail = f"Likely wash trading: VA {score_val}/100{sample_str}."
        else:
            # band == 'unknown' / low confidence: half credit, don't punish
            va_status = "warn"
            conf_label = confidence or "low"
            va_detail = (f"Inconclusive ({conf_label} confidence): VA "
                         f"{score_val}/100{sample_str}.")
        checks.append(RiskCheck("volume_authenticity", "Volume Authenticity",
                                va_status, va_detail, 15))
    elif va and va.get("skipped_reason"):
        # Skipped (e.g. too few swaps to analyze) — don't move the score.
        checks.append(RiskCheck("volume_authenticity", "Volume Authenticity",
                                "unknown",
                                f"Skipped: {va.get('skipped_reason')}", 0))

    # BRI bundle risk factor — deduct from score if high coordination detected.
    # Fixed weight 15 so the score's denominator stays stable regardless of
    # outcome — pass earns full credit, warn half, fail zero.
    bundle_report = report.get("bundles") or {}
    avg_bri = bundle_report.get("avg_bri", 0) or 0
    high_clusters = bundle_report.get("high_clusters", 0) or 0
    risky_supply = bundle_report.get("risky_supply_pct", 0) or 0
    if bundle_report.get("status") not in (None, "INSUFFICIENT_DATA"):
        if avg_bri >= 70 or (high_clusters >= 3 and risky_supply >= 10):
            bri_status = "fail"
            bri_detail = (f"High coordination: {high_clusters} risky clusters, "
                          f"avg BRI {avg_bri}%, {risky_supply}% risky supply.")
        elif avg_bri >= 40 or high_clusters >= 1:
            bri_status = "warn"
            bri_detail = (f"Moderate coordination: {high_clusters} risky clusters, "
                          f"avg BRI {avg_bri}%, {risky_supply}% risky supply.")
        else:
            bri_status = "pass"
            bri_detail = f"Low coordination risk: avg BRI {avg_bri}%, {risky_supply}% risky supply."
        checks.append(RiskCheck("bundle_coordination", "Bundle / Coordination Risk",
                                bri_status, bri_detail, 15))

    earned = 0
    max_score = 0
    # Coverage accounting (F11/F16): for every check we attempted, sum its full
    # intended weight; separately sum the full weight of the checks that came
    # back with real data (status != "unknown"). The ratio is surfaced as
    # `coverage` so consumers can deprioritize thinly-sourced scores. This does
    # NOT change the score math — it only adds transparency.
    verified_weight = 0
    possible_weight = 0
    for c in checks:
        max_score += c.weight
        if c.status == "pass":
            earned += c.weight
        elif c.status == "warn":
            earned += int(c.weight * 0.5)
        full_w = CHECK_FULL_WEIGHTS.get(c.id, c.weight)
        possible_weight += full_w
        if c.status != "unknown":
            verified_weight += full_w
    base_pct = int(round((earned / max_score) * 100)) if max_score else 0
    base_pct = max(0, min(100, base_pct))
    coverage = round(verified_weight / possible_weight, 3) if possible_weight else 0.0

    # ------------------------------------------------------------------
    # Risk modifiers (F1/F2/F4). Each modifier subtracts `penalty` points
    # from the base 0-100 score. Modifiers never raise the score — they
    # only express new failure modes the legacy `checks` array can't see.
    #
    # When every modifier is disabled or returns penalty=0, `pct ==
    # base_pct` and the response is byte-identical to the legacy shape
    # except for the (empty-defaulted) `risk_modifiers` key. This is the
    # invariant tested in test_score_integration.py.
    # ------------------------------------------------------------------
    modifiers: Dict[str, Any] = report.get("risk_modifiers") or {}
    total_penalty = 0
    for name, mod in modifiers.items():
        if not isinstance(mod, dict):
            continue
        p = mod.get("penalty") or 0
        try:
            total_penalty += int(p)
        except (TypeError, ValueError):
            log.warning("risk_modifier %s has non-int penalty: %r", name, p)

    # ------------------------------------------------------------------
    # F4 MSIS × VA combined-cap rule (per spec, Feature 4 § Suggested
    # Score Weight):
    #
    #   "If both MSIS FAIL and VA is `likely_wash`, apply a combined cap
    #    of +18 (not +25) to avoid over-penalizing."
    #
    # MSIS detects micro-level sandwich signatures; VA detects macro-level
    # wash patterns. When both fire on the same token they're describing
    # different facets of the SAME wash operation, so we cap the joint
    # penalty contribution at 18 instead of the naive sum (which would be
    # MSIS_PENALTY_FAIL=10 plus VA's full point loss reflected in checks[]).
    #
    # Implementation: when MSIS=FAIL and VA band=="likely_wash", if the
    # combined deduction MSIS contributes here plus the VA-attributable
    # share already baked into base_pct exceeds 18, claw back the excess.
    # We approximate the VA share as (max_weight_for_VA * 1.0) so the
    # arithmetic is conservative and never raises the score above what it
    # would have been with MSIS alone.
    # ------------------------------------------------------------------
    msis_mod = modifiers.get("msis") if isinstance(modifiers.get("msis"), dict) else None
    msis_band = (msis_mod or {}).get("band")
    msis_penalty = int((msis_mod or {}).get("penalty") or 0)

    va_block = report.get("volume_authenticity") or {}
    va_band = (va_block or {}).get("band") if isinstance(va_block, dict) else None

    msis_va_cap_applied = False
    msis_va_cap_clawback = 0
    if msis_band == "FAIL" and va_band == "likely_wash":
        # The VA "likely_wash" outcome already failed the `volume_authenticity`
        # check, which deducted its weight from `earned` above. The exact VA
        # weight is whatever was registered in CHECK_DEFS for `volume_authenticity`
        # (the spec sketches it at ~15 pts). Approximate the VA share of the
        # base-score reduction as that registered weight, scaled to 0-100.
        va_weight = 0
        for c in checks:
            if c.id == "volume_authenticity":
                va_weight = int(c.weight)
                break
        va_share_pts = int(round((va_weight / max_score) * 100)) if max_score else 0
        combined_pts = msis_penalty + va_share_pts
        if combined_pts > 18:
            msis_va_cap_clawback = combined_pts - 18
            total_penalty = max(0, total_penalty - msis_va_cap_clawback)
            msis_va_cap_applied = True
            log.info(
                "risk: MSIS×VA combined cap applied (MSIS=+%d, VA=+%d est., clawback=-%d)",
                msis_penalty, va_share_pts, msis_va_cap_clawback,
            )

    pct = max(0, min(100, base_pct - total_penalty))
    label = "Good" if pct >= 80 else "Warning" if pct >= 50 else "Danger"
    return {
        "score": pct,
        "base_score": base_pct,
        "modifier_penalty": total_penalty,
        "max_score": 100,
        "label": label,
        "top_holders_pct": round(top_pct, 2) if top_pct is not None else None,
        # Score confidence (F11/F16): fraction of the full intended check weight
        # that was actually verified (0.0–1.0). A 90 at coverage 0.9 is far more
        # trustworthy than a 90 at coverage 0.4. Additive — does not change the
        # score; consumers may deprioritize low-coverage tokens.
        "coverage": coverage,
        "checks": [asdict(c) for c in checks],
        "risk_modifiers": modifiers,
        # Surface the MSIS×VA combined-cap decision for observability.
        # Consumers can ignore these fields; they're informational.
        "msis_va_combined_cap_applied": msis_va_cap_applied,
        "msis_va_combined_cap_clawback": msis_va_cap_clawback,
    }
