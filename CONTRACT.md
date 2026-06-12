# API Contract: `POST /api/scan/bundles`

This document pins the request/response JSON shape of the full scan endpoint
(`POST /api/scan/bundles`) that downstream consumers — notably **solscanner** —
depend on. The shape is **backward compatible**: existing fields keep their
names, types, and placement. New fields (e.g. `risk.coverage`) are **additive**
and may be safely ignored by older consumers.

> The lighter endpoints `POST /api/scan` (no bundles) and `GET /api/bundles/{mint}`
> (bundles fast path) return subsets/supersets of this same shape. This contract
> describes the maximal `/api/scan/bundles` response.

---

## Request

```json
{ "mint_address": "So11111111111111111111111111111111111111112" }
```

| Field          | Type   | Required | Notes                                  |
|----------------|--------|----------|----------------------------------------|
| `mint_address` | string | yes      | Base58 SPL mint. Validated server-side.|

`Content-Type: application/json`.

---

## Response (top level)

The endpoint never throws for partial data — any sub-analyzer that fails is
reported as `null` (or a degraded payload) and its reason is appended to
`warnings`. A `500` is only returned if the whole scan aborts.

```jsonc
{
  "mint": "So111...112",
  "mint_info":        { /* see below | null */ },
  "token_supply":     { /* RPC getTokenSupply result | absent on failure */ },
  "holders":          [ /* see below */ ],
  "metadata":         { /* see below | null */ },
  "deployer":         { /* see below | null */ },
  "deployer_history": { /* see below | null */ },
  "dexscreener":      { /* raw DexScreener block | null */ },
  "jupiter":          { /* raw Jupiter token block | null */ },
  "lp_burn":          { /* see below */ },
  "honeypot":         { /* see below | null */ },
  "volume_authenticity": { /* see below | null */ },
  "bundles":          { /* see below | null */ },
  "risk_modifiers":   { /* see below */ },
  "risk":             { /* see below — the scored verdict */ },
  "warnings":         [ "mint_info: ...", "ceber: ..." ],
  "elapsed_ms":       1234,
  "cached":           false
}
```

| Field          | Type            | Notes                                                        |
|----------------|-----------------|--------------------------------------------------------------|
| `mint`         | string          | Echo of the validated mint.                                  |
| `holders`      | array           | Always present (may be empty).                               |
| `bundles`      | object \| null  | `null` when bundle analysis was skipped or failed.           |
| `risk`         | object          | Always present. The canonical score block (below).           |
| `risk_modifiers` | object        | Map of modifier id → payload. `{}` when none enabled.        |
| `warnings`     | string[]        | Human-readable degradation notes. Order not guaranteed.      |
| `elapsed_ms`   | int             | Server-measured wall time.                                   |
| `cached`       | bool            | `true` when served from the per-mint full-scan cache.        |

---

## `risk` (scored verdict)

This is the block solscanner reads for the score, tier, and per-check breakdown.

```jsonc
{
  "score": 100,                 // 0–100 final score (base_score - modifier_penalty, clamped)
  "base_score": 100,            // score from weighted checks alone, before modifiers
  "modifier_penalty": 0,        // total points subtracted by risk_modifiers
  "max_score": 100,             // constant 100
  "label": "Good",              // "Good" (>=80) | "Warning" (50-79) | "Danger" (<50)
  "top_holders_pct": 1.0,       // top-10 holder concentration % (or null)
  "coverage": 1.0,              // NEW (F11/F16): fraction of intended check weight verified, 0.0-1.0
  "checks": [ /* RiskCheck[] */ ],
  "risk_modifiers": { /* echoed map of modifier payloads */ },
  "msis_va_combined_cap_applied": false,    // informational
  "msis_va_combined_cap_clawback": 0        // informational
}
```

### `coverage` (additive, non-breaking)

`coverage` is a transparency metric in `[0.0, 1.0]`: the fraction of the full
intended check weight (sum of `CHECK_FULL_WEIGHTS` = **140**) that was actually
verified. A check whose data could not be obtained is reported with
`status: "unknown"` and `weight: 0` (it earns no credit **and** does not shrink
the scoring denominator). `coverage` does **not** change `score` — a `90` at
`coverage: 0.9` is more trustworthy than a `90` at `coverage: 0.4`, and consumers
may deprioritize low-coverage tokens. Consumers that ignore `coverage` see
identical scoring behavior to before this field existed.

### `checks[]` — `RiskCheck`

```jsonc
{
  "id": "lp_burn",                       // stable identifier (see ids below)
  "label": "Liquidity Burn/Lock",        // display label
  "status": "pass",                      // "pass" | "warn" | "fail" | "unknown"
  "detail": "99% burned",                // human-readable explanation
  "weight": 15,                          // points this check contributes
  "burned_pct": 99.0,                    // optional, lp_burn only (else null)
  "locked_pct": 0.0,                     // optional, lp_burn only (else null)
  "unlocked_pct": 1.0                    // optional, lp_burn only (else null)
}
```

Stable check `id`s and their full intended weights:

| `id`                    | Full weight |
|-------------------------|-------------|
| `mint_authority`        | 20          |
| `freeze_authority`      | 15          |
| `metadata_immutable`    | 10          |
| `top_holders`           | 15          |
| `liquidity`             | 15          |
| `lp_burn`               | 15          |
| `deployer_rep`          | 5           |
| `honeypot`              | 15          |
| `volume_authenticity`   | 15          |
| `bundle_coordination`   | 15          |
| **total**               | **140**     |

> **LP neutrality (F10):** when LP burn/lock cannot be verified, `lp_burn` is
> emitted with `status: "unknown"` and `weight: 0` — neither half-credit nor a
> penalty. It is excluded from both numerator and denominator of the score, and
> reflected in `coverage`.

> A check with `status: "unknown"` is **omitted from scoring entirely** (weight 0).
> `volume_authenticity` is **absent from `checks[]`** if the report carries no
> `volume_authenticity` payload at all (legacy reports); when present-but-skipped
> it appears with `status: "unknown"`, `weight: 0`.

---

## `bundles`

BRI cluster analysis. `null` when skipped/failed; otherwise:

```jsonc
{
  "status": "OK",                 // "OK" | "UNCOORDINATED" | "INSUFFICIENT_DATA"
  "total_clusters": 1,
  "clusters": [
    {
      "tier": "HIGH",             // "LOW" | "MEDIUM" | "HIGH" | "VERY_HIGH"
      "top_funder": "RUG_FUNDER",
      "wallets": [ "C0", "C1" ],
      "risky_supply_pct": 12.5
      /* plus per-cluster BRI sub-scores */
    }
  ],
  "avg_bri": 5,
  "high_clusters": 0,
  "risky_supply_pct": 1
}
```

---

## `volume_authenticity`

Wash-trading detector. `null` when skipped/failed.

```jsonc
{
  "ok": true,
  "band": "organic",             // "organic" | "unknown" | "likely_wash" | ...
  "score": 9,                    // 0-100 wash-likelihood (higher = more suspicious)
  "confidence": "high",          // "high" | "low" | ...
  "sample": { "swaps_inspected": 75, "unique_signers": 70 },
  "skipped_reason": null         // set (string) and ok=false when not run
}
```

Maps into the `volume_authenticity` check: `organic`→`pass`, `unknown`→`warn`,
wash bands→`fail`. A skipped VA (`ok:false`) yields no penalty.

---

## `honeypot`

```jsonc
{ "status": "pass", "detail": "sells succeed" }   // status: "pass" | "warn" | "fail"
```

---

## `lp_burn`

```jsonc
// verifiable:
{ "available": true, "burned_pct": 99, "locked_pct": 0, "unlocked_pct": 1, "detail": "99% burned" }
// unverifiable (F10): neutral — produces a status:"unknown", weight:0 check
{ "available": false }
```

---

## `risk_modifiers`

Map of modifier `id` → payload. Empty `{}` when none are enabled. Each modifier
subtracts `penalty` points from `base_score`. Known ids: `bcvs` (F1), `ceber`
(F2), `cmss` (F3), `msis` (F4).

```jsonc
{
  "bcvs": { "enabled": true, "ok": true,  "band": "FAIL", "penalty": 15 },
  "ceber":{ "enabled": true, "ok": false, "band": "WARN", "penalty": 7 },
  "msis": { "enabled": true, "ok": false, "band": "FAIL", "penalty": 10,
            "details": { "incidents": 3, "txs_inspected": 100 } }
}
```

| Field            | Type            | Notes                                                       |
|------------------|-----------------|-------------------------------------------------------------|
| `enabled`        | bool            | Disabled modifiers contribute `penalty: 0`.                 |
| `ok`             | bool            | Whether the analysis ran cleanly.                           |
| `band`           | string \| null  | `"FAIL"` / `"WARN"` / `"PASS"` (casing varies per modifier).|
| `penalty`        | int             | Points subtracted. Garbage/non-int → treated as 0.          |
| `skipped_reason` | string          | Present when the modifier was skipped (penalty 0).          |

Non-dict modifier values are ignored. `modifier_penalty` in `risk` is the sum of
all valid penalties; `score = clamp(base_score - modifier_penalty, 0, 100)`.

---

## Backward-compatibility guarantees

- All fields documented prior to the audit retain their names, types, and nesting.
- `risk.coverage` is the only new top-of-`risk` field and is **additive**.
- Unverifiable LP now surfaces as `status:"unknown"`/`weight:0` rather than a
  half-credit `warn`/`weight:15`; the `lp_burn` check id and the response shape
  are unchanged.
- `bundles`, `volume_authenticity`, and `risk_modifiers` remain top-level keys
  with the placement shown above.
