# RugScan

A Solana token risk scanner. Given a mint address it runs ~10 on-chain and market
checks (authorities, holders, liquidity, honeypot, bundle/coordination, wash-trade,
metadata, deployer), returns a single 0-145 score with a tier (Good / Warning /
Danger), and exposes the result via HTTP. A React frontend lets you scan tokens by
hand; **solscanner** calls the same `/api/scan/bundles` endpoint on every new pair.

```
                              ┌──────────────────────────┐
   Manual scan ──HTTP──▶      │  rugscan FastAPI (8000)  │
   solscanner   ──HTTP──▶     │   backend/server.py      │
                              │   backend/services/*.py  │
                              └─────────┬────────────────┘
                                        │
                       Helius RPC  ◀────┼────▶  DexScreener / Jupiter
                                        │
                              ┌─────────▼────────┐
                              │ score (0-145)    │
                              │ + per-check JSON │
                              └──────────────────┘
```

This README is the single source of truth for the repo. **If you only read one
file in this repo, read this one.**

---

## Table of contents

1. [What's in the repo](#whats-in-the-repo)
2. [Architecture & data flow](#architecture--data-flow)
3. [Score model (after PR #12)](#score-model-after-pr-12)
4. [Risk modifiers (F1+)](#risk-modifiers-f1)
5. [Environment variables](#environment-variables)
6. [API reference](#api-reference)
7. [Common tasks (cookbook)](#common-tasks-cookbook)
8. [Tests](#tests)
9. [Deploy (VM)](#deploy-vm)
10. [Cross-repo wiring](#cross-repo-wiring)
11. [Rules of engagement (for agents)](#rules-of-engagement-for-agents)
12. [Common pitfalls](#common-pitfalls)

---

## What's in the repo

```
rugscan/
├── README.md                    ← you are here
├── design_guidelines.md         Visual design notes for the frontend
├── backend_test.py              Top-level smoke test (runs against a live server)
├── test_core.py                 Pure-function unit tests
├── backend/
│   ├── server.py                FastAPI app, all HTTP routes live here
│   ├── requirements.txt         Python deps (fastapi, httpx, solders, …)
│   ├── data/                    Local SQLite DBs (positions, alerts log)
│   ├── scripts/                 One-off CLI helpers
│   ├── services/
│   │   ├── scanner.py           Score aggregator. Calls every check, returns
│   │   │                         the final {score, tier, checks[],
│   │   │                         risk_modifiers{}} payload.
│   │   ├── volume_authenticity.py  F3: wash-trade detector (5 sub-scores).
│   │   ├── bundle_detector.py   F2 (PR-A): coordinated-buy detection.
│   │   ├── pumpfun_velocity.py  F1: bonding-curve velocity score (BCVS).
│   │   │                         Pump.fun mints only. Default OFF.
│   │   ├── msis.py              F4: MEV sandwich index score (sandwich
│   │   │                         pattern detection on early swap tape).
│   │   │                         Default OFF.
│   │   ├── ceber.py             F2: cluster early-buyer entity recurrence.
│   │   │                         Own SQLite cache + read-only digest DB.
│   │   │                         Default OFF.
│   │   ├── honeypot.py          Sell-simulation against Jupiter quote API.
│   │   ├── liquidity_watcher.py LP burn/lock state.
│   │   ├── fib_analyzer.py      Fibonacci retracement levels (positions UI).
│   │   ├── alert_dispatcher.py  Telegram sender (watchlist + exits channels).
│   │   ├── alert_log.py         Persists every sent alert.
│   │   ├── position_tracker.py  Background loop: polls live positions, fires
│   │   │                         T5/T10/T15/backstop exit alerts.
│   │   └── positions_db.py      SQLite layer for /api/positions.
│   └── tests/
│       ├── test_alerts.py
│       ├── test_honeypot.py
│       ├── test_positions.py
│       ├── test_volume_authenticity.py    F3 unit tests
│       └── test_score_integration.py      PR #12 score-shape contract test
└── frontend/                    React 18 + Tailwind + Radix + framer-motion
    ├── package.json
    ├── tailwind.config.js
    └── src/                     UI: scan form, results card, positions panel
```

---

## Architecture & data flow

1. **Entry point**: `backend/server.py` (FastAPI, port 8000).
2. A scan request hits `/api/scan/bundles` with `{mint}`.
3. `services/scanner.py::scan_token()` runs the checks (some sequentially, some
   in `asyncio.gather`). Each check returns a dict with `status` (`pass` / `warn`
   / `fail`) and a `details` blob.
4. `scanner.py` applies the fixed weights table (see below) → `score`, `tier`.
5. Response JSON ships back to the caller. Solscanner reads `score`, `tier`,
   `volume_authenticity.band`, and `bundle_detector.cluster_count` to decide
   whether to forward the alert to Telegram.

The positions loop (`position_tracker.py`) is a separate background task started
on FastAPI startup. It only runs if `EXITS_ENABLED=true`.

---

## Score model (after PR #12)

**Weights are fixed.** Do not reintroduce per-token variable weights — that bug
was killed in PR #12 (commit `204c963`) because it made the score impossible to
reason about.

| Check                       | Weight | pass / warn / fail |
| --------------------------- | ------ | ------------------ |
| Mint Authority Revoked      | 20     | 20 / —   / 0       |
| Freeze Authority Revoked    | 15     | 15 / —   / 0       |
| Top Holders Healthy         | 15     | 15 / 7   / 0       |
| Has DEX Liquidity           | 15     | 15 / 7   / 0       |
| Volume Authenticity (F3)    | 15     | 15 / 7   / 0       |
| Bundle / Coordination (F2)  | 15     | 15 / 7   / 0       |
| Liquidity Burn / Lock       | 15     | 15 / 7   / 0       |
| Honeypot Check              | 15     | 15 / 7   / 0       |
| Metadata Immutable          | 10     | 10 / —   / 0       |
| Deployer Reputation         | 5      | 5  / 2   / 0       |
| **Max total**               | **145**|                    |

Tiers:

- `Good`   — score ≥ 80
- `Warning`— 50 ≤ score < 80
- `Danger` — score < 50

**`score` vs `base_score`.** As of F1 the response also carries a
`base_score` (= legacy score from `checks[]` alone) and a `modifier_penalty`
(sum of penalties from `risk_modifiers`). The displayed `score` is
`max(0, base_score - modifier_penalty)`. When every modifier is disabled or
returns penalty 0, `score == base_score` and the response is identical to
the legacy contract.

### Volume Authenticity (F3) band mapping

`services/volume_authenticity.py` returns a `band` and a 0-100 `score`. Scanner
collapses it to the standard pass/warn/fail:

| band            | scanner status |
| --------------- | -------------- |
| `organic`       | pass (15)      |
| `suspicious`    | warn (7)       |
| `unknown`       | warn (7)       |
| `likely_wash`   | fail (0)       |

VA payload shape (returned inside `/api/scan/bundles` response):

```json
{
  "ok": true,
  "confidence": "high|low|unavailable",
  "skipped_reason": null,
  "score": 47,
  "band": "organic|suspicious|likely_wash|unknown",
  "sub_scores": [
    {"name": "buy_sell_symmetry",    "score": 94, "weight": 0.20, "skipped": false},
    {"name": "tx_size_dispersion",   "score": 60, "weight": 0.20, "skipped": false},
    {"name": "wallet_concentration", "score": 30, "weight": 0.25, "skipped": false},
    {"name": "time_clustering",      "score": 55, "weight": 0.20, "skipped": false},
    {"name": "volume_liquidity_ratio","score": 40,"weight": 0.15, "skipped": false}
  ],
  "sample": {
    "swaps_inspected": 200,
    "unique_signers":  135,
    "total_sol":       12.4,
    "pair_address":    "…"
  }
}
```

---

## Risk modifiers (F1+)

Risk modifiers are a parallel mechanism to the `checks[]` array. They
represent failure modes the legacy checks can't see (e.g. pre-DEX bonding
curve behaviour, cross-token wallet reputation, MEV signatures). Each
modifier returns a penalty in *score points* (0–100 scale), which is
subtracted from `base_score`.

**Invariant:** with every modifier disabled (the default), the response is
byte-identical to the legacy contract except for an empty `risk_modifiers`
key. This is enforced by `tests/test_score_integration.py`.

### Currently implemented

| Key     | Feature                                | Repo entry                     | Default state                 | Max penalty |
| ------- | -------------------------------------- | ------------------------------ | ----------------------------- | ----------- |
| `bcvs`  | Bonding Curve Velocity (F1)            | `services/pumpfun_velocity.py` | OFF (`BCVS_ENABLED=false`)    | 15          |
| `ceber` | Cluster Early-Buyer Recurrence (F2)    | `services/ceber.py`            | OFF (`CEBER_ENABLED=false`)   | 15          |
| `msis`  | MEV Sandwich Intensity Score (F4)      | `services/msis.py`             | OFF (`MSIS_ENABLED=false`)    | 10          |

### Modifier payload shape

```json
{
  "enabled": true,
  "ok": true,
  "is_pumpfun": true,
  "band": "pass|warn|fail|skipped",
  "penalty": 0,
  "skipped_reason": null,
  "details": { /* feature-specific */ }
}
```

`skipped_reason` is one of:

- `disabled`              — env switch is off
- `not_pumpfun`           — BCVS: bonding-curve PDA doesn't exist for this mint
- `not_migrated`          — BCVS: still on the curve, no graduation data yet
- `no_pda_lib`            — BCVS: `solders` not installed (sandbox / dev env)
- `bad_mint`              — mint address failed validation
- `rpc_error:*`           — transient RPC failure; will retry next scan
- `no_signatures` / `no_block_times` — PDA exists but had no usable history
- `insufficient_history`  — CEBER: not enough rugged-token cohorts ingested yet (cold start)
- `no_buyers_found`       — CEBER: Helius returned no swap events for this mint
- `no_helius_key`         — MSIS: `HELIUS_API_KEY` not set
- `no_swaps_found`        — MSIS: Helius returned no swap txs for this mint
- `no_clean_swaps`        — MSIS: tape contained only pool-rebalance / multi-router txs

All skipped reasons yield `penalty: 0` — we never penalize a token because
our infrastructure failed.

### Adding a new modifier (recipe)

1. Create `backend/services/<feature>.py` with an `analyze(mint) -> dict`
   returning the payload shape above.
2. Add an `<FEATURE>_ENABLED` env var, defaulted to `false`.
3. In `services/scanner.py::scan_mint`, splice a try/except block alongside
   the existing BCVS call.
4. Add modifier-shape assertions to `tests/test_score_integration.py`.
5. Expose a standalone endpoint at `/api/scan/<feature>` so solscanner can
   call it independently of the full scan.
6. Add the row to the table above and an entry to the env-var table below.

---

## Environment variables

All env vars live in `backend/.env` (gitignored). Required ones are marked **req**.

| Variable                          | Default                | Purpose                                                  |
| --------------------------------- | ---------------------- | -------------------------------------------------------- |
| `HELIUS_API_KEY` **req**          | —                      | Helius RPC + enhanced-tx API key                         |
| `SOLANA_RPC_URL`                  | Helius public          | Override the RPC endpoint                                |
| `CORS_ORIGINS`                    | `*`                    | Comma-separated origins for the frontend                 |
| `CACHE_TTL_SECONDS`               | `60`                   | TTL on the basic scan cache                              |
| `BUNDLE_CACHE_TTL_SECONDS`        | `300`                  | TTL on the bundle/coordination cache                     |
| `DEXSCREENER_BASE`                | dexscreener.com        | DexScreener API base                                     |
| **Alerts (watchlist channel)**    |                        |                                                          |
| `ALERTS_ENABLED`                  | `false`                | Master switch for watchlist alerts                       |
| `WATCHLIST_BOT_TOKEN`             | —                      | Telegram bot token for watchlist alerts                  |
| `WATCHLIST_CHAT_ID`               | —                      | Telegram chat ID for watchlist alerts                    |
| `WATCHLIST_ALERT_COOLDOWN_SECONDS`| `3600`                 | Per-mint dedupe window                                   |
| **Exit alerts (positions loop)**  |                        |                                                          |
| `EXITS_ENABLED`                   | `false`                | Master switch for the positions loop + exit alerts       |
| `EXITS_BOT_TOKEN`                 | —                      | Telegram bot token for exits                             |
| `EXITS_CHAT_ID`                   | —                      | Telegram chat ID for exits                               |
| `POSITION_POLL_INTERVAL_SEC`      | `30`                   | How often the positions loop wakes up                    |
| `EXIT_BACKSTOP_PCT`               | `-25`                  | Hard stop-loss (% from entry)                            |
| `EXIT_CONSOLIDATION_WINDOW_SEC`   | `900`                  | Window for T5/T10/T15 consolidation                      |
| `DEFAULT_FEES_BUFFER_PCT`         | `2`                    | Reserved % to cover swap fees in PnL math                |
| `REENTRY_GUARD_HOURS`             | `6`                    | Block re-opening the same mint within N hours            |
| **Volume Authenticity (F3)**      |                        |                                                          |
| `VOLAUTH_SAMPLE_LIMIT`            | `200`                  | Max swaps to inspect                                     |
| `VOLAUTH_MIN_INSPECTED`           | `40`                   | Below this → `confidence: low`                           |
| `VOLAUTH_RPC_TIMEOUT`             | `10`                   | Seconds before VA gives up on RPC                        |
| **Bonding Curve Velocity (F1, BCVS)** |                    |                                                          |
| `BCVS_ENABLED`                    | `false`                | Master switch                                            |
| `BCVS_CACHE_TTL_SECONDS`          | `86400`                | Bonding-curve data is immutable post-migration           |
| `BCVS_MAX_SIGS`                   | `1000`                 | Pagination ceiling on `getSignaturesForAddress`          |
| `BCVS_RPC_TIMEOUT`                | `12`                   | Seconds before BCVS gives up on RPC                      |
| `BCVS_FAST_SEC`                   | `30`                   | `time_to_grad` below this is “fast”                      |
| `BCVS_SLOW_SEC`                   | `300`                  | `time_to_grad` below this is “median”                    |
| `BCVS_THIN_STEPS`                 | `100`                  | `steps_to_grad` below this is “thin”                     |
| `BCVS_MID_STEPS`                  | `300`                  | `steps_to_grad` below this is “median”                   |
| `BCVS_PENALTY_FAIL`               | `15`                   | Score-point penalty on FAIL                              |
| `BCVS_PENALTY_WARN`               | `7`                    | Score-point penalty on WARN                              |
| `PUMPFUN_PROGRAM_ID`              | canonical Pump.fun     | Override only for forks                                  |
| **Cluster Early-Buyer Recurrence (F2, CEBER)** |           |                                                          |
| `CEBER_ENABLED`                   | `false`                | Master switch                                            |
| `CEBER_BUYERS_PER_TOKEN`          | `20`                   | First-N buyer cohort size (per token)                    |
| `CEBER_MIN_RUG_COHORTS`           | `25`                   | Cold-start gate; below this → `insufficient_history`     |
| `CEBER_FAIL_PCT`                  | `30`                   | Overlap % triggering FAIL band                           |
| `CEBER_WARN_PCT`                  | `15`                   | Overlap % triggering WARN band                           |
| `CEBER_PENALTY_FAIL`              | `15`                   | Score-point penalty on FAIL                              |
| `CEBER_PENALTY_WARN`              | `7`                    | Score-point penalty on WARN                              |
| `CEBER_RUG_PCT_THRESHOLD`         | `-80`                  | Digest snapshot pct ≤ this → classified rugged           |
| `CEBER_RUG_MIN_AGE_HOURS`         | `24`                   | Min alert age before a token can be classified           |
| `CEBER_HTTP_TIMEOUT`              | `8`                    | Helius enhanced-tx timeout (seconds)                     |
| `CEBER_CACHE_TTL_S`               | `3600`                 | In-process per-mint cache TTL                            |
| `CEBER_DB_PATH`                   | `backend/data/ceber.db`| Owned SQLite file (gitignored)                           |
| `DIGEST_DB_PATH`                  | _(unset)_              | Read-only path to digest SQLite. On the VM: `/home/agencyboldsights/scanners/digest/data/digest.db` |
| **MEV Sandwich Intensity Score (F4, MSIS)** |          |                                                          |
| `MSIS_ENABLED`                    | `false`                | Master switch                                            |
| `MSIS_TX_WINDOW`                  | `100`                  | First-N swap txs scanned per mint (oldest first)          |
| `MSIS_SLOT_WINDOW`                | `2`                    | Max slots between attacker buy + matching sell (≈2 = 800ms) |
| `MSIS_MAX_GAP`                    | `4`                    | Max ordinal gap (events) between attacker buy + sell      |
| `MSIS_PCT_FAIL`                   | `40`                   | `sandwiched_volume_pct` ≥ this → FAIL (spec-aligned)      |
| `MSIS_PCT_WARN`                   | `15`                   | `sandwiched_volume_pct` ≥ this → WARN (spec-aligned)      |
| `MSIS_PENALTY_FAIL`               | `10`                   | Score-point penalty on FAIL                               |
| `MSIS_PENALTY_WARN`               | `5`                    | Score-point penalty on WARN                               |
| `MSIS_POOL_MIN_HITS`              | `3`                    | Wallet appearing as mint counterparty in ≥N txs is treated as pool |
| `MSIS_HTTP_TIMEOUT`               | `8`                    | Helius enhanced-tx timeout (seconds)                     |
| `MSIS_CACHE_TTL_S`                | `3600`                 | In-process per-mint cache TTL                            |

**MSIS spec alignment notes (v2):**

- Bands key on `sandwiched_volume_pct = sandwiched_sol / total_sol × 100` (SOL volume in detected sandwiches as a share of total SOL volume in the scan window), **not** raw incident counts.
- New payload fields under `details`: `sandwiched_volume_pct`, `sandwiched_sol`, `total_sol`. The diagnostic `incidents` count is retained for ops.
- Combined cap with Volume Authenticity: when MSIS = `FAIL` **and** VA `band == "likely_wash"`, the combined contribution of MSIS penalty + VA penalty share is **capped at +18 points** by `compute_risk()`. Surfaces in the response as `msis_va_combined_cap_applied` + `msis_va_combined_cap_clawback`.
- Legacy env vars `MSIS_FAIL_COUNT` and `MSIS_WARN_COUNT` are now ignored. Setting them emits a `DeprecationWarning` but does not crash — you can safely leave them in old `.env` files until you clean them up.

**Sanity check**: `curl http://127.0.0.1:8000/api/health` should print
`{"status":"ok"}` with `alerts_enabled` reflecting the env.

---

## API reference

Base URL on the VM: `http://127.0.0.1:8000` (Caddy proxies it publicly).

### Health

```
GET /api/health
→ {"status":"ok","alerts_enabled":bool,"exits_enabled":bool,"positions_loop":bool}
```

### Scan

```
POST /api/scan           { "mint": "<base58>" }
GET  /api/scan/{mint}                              ← convenience GET
POST /api/scan/bundles   { "mint": "<base58>" }    ← full scan w/ F2+F3
POST /api/scan/pumpfun   { "mint": "<base58>" }    ← BCVS / F1 only (fast)
POST /api/scan/ceber     { "mint": "<base58>" }    ← CEBER / F2 only (overlap query)
POST /api/scan/msis      { "mint": "<base58>" }    ← MSIS / F4 only (sandwich tape)
POST /api/admin/ceber/ingest?limit=N                ← admin: harvest rugged cohorts from digest
GET  /api/bundles/{mint}                           ← bundle-detector only
```

`/api/scan/pumpfun` returns the BCVS modifier payload (see [Risk modifiers](#risk-modifiers-f1)). It is safe to call with `BCVS_ENABLED=false` — the
response will simply have `enabled: false, penalty: 0, skipped_reason:
"disabled"`.

`POST /api/scan/bundles` is the canonical endpoint used by solscanner. Response:

```json
{
  "mint": "…",
  "score": 92,
  "tier": "Good",
  "checks": [ {"name":"…","status":"pass|warn|fail","weight":15,"awarded":15,"details":{…}}, … ],
  "volume_authenticity": { /* see VA payload above */ },
  "bundle_detector":     { "cluster_count": 3, "largest_cluster": 7, … }
}
```

### Watchlist (manual UI)

```
GET    /api/watchlist
POST   /api/watchlist        { mint, label? }
DELETE /api/watchlist/{mint}
```

### Alerts

```
POST /api/alerts/snooze   { mint, minutes }
POST /api/alerts/mute     { mint, until_iso? }     ← omit until_iso for forever
GET  /api/alerts/log?limit=100
```

### Positions

```
GET  /api/positions
GET  /api/positions/{position_id}
POST /api/positions                           { mint, entry_price, size_sol, … }
POST /api/positions/{position_id}/close       { reason?, exit_price? }
POST /api/positions/_diag/tick                ← force one positions-loop iteration
```

### Telegram callbacks

```
POST /api/telegram/callback   ← webhook for inline-button presses (snooze etc.)
```

---

## Common tasks (cookbook)

### 1. Run the backend locally

`requirements.txt` lives inside `backend/` — install it from the repo root
so the venv lives alongside it (matches the layout on the VM).

```bash
cd ~/rugscan
python3 -m venv venv
source venv/bin/activate
pip install -r backend/requirements.txt
cp backend/.env.example backend/.env   # then fill in HELIUS_API_KEY
cd backend
uvicorn server:app --host 0.0.0.0 --port 8000 --reload
```

The `__main__` block in `server.py` defaults to `port=8000` and binds to
`127.0.0.1`, so `python backend/server.py` is also valid for a quick test
(no `--reload`, localhost-only).

### 2. Scan a token from the CLI

```bash
curl -s -X POST http://127.0.0.1:8000/api/scan/bundles \
  -H 'Content-Type: application/json' \
  -d '{"mint":"So11111111111111111111111111111111111111112"}' | jq .
```

### 3. Add a new check to the score

1. Create `backend/services/<my_check>.py` with an async `run(mint, ctx) -> dict`
   returning `{"status": "pass|warn|fail", "details": {…}}`.
2. In `services/scanner.py`, add a row to the **fixed weights table** at the top
   of the file. Pick a weight that keeps the max total sensible (5/10/15/20).
3. Call `await my_check.run(mint, ctx)` inside `scan_token()`, append the result
   to `checks`.
4. Update `test_score_integration.py` to assert the new check appears with the
   expected weight when given a known fixture.
5. Update the table in this README under **Score model**.

### 4. Tune Volume Authenticity sensitivity

Cheapest knob is `VOLAUTH_SAMPLE_LIMIT` (more swaps = higher confidence, more
RPC cost). Do **not** rewrite the band thresholds without writing a fixture in
`test_volume_authenticity.py` first — the bands are tuned against real wash-trade
samples.

### 5. Mute a noisy token

```bash
curl -X POST http://127.0.0.1:8000/api/alerts/mute \
  -H 'Content-Type: application/json' \
  -d '{"mint":"<mint>"}'   # forever — omit until_iso
```

### 6. Force a positions-loop tick (debugging exit alerts)

```bash
curl -X POST http://127.0.0.1:8000/api/positions/_diag/tick
```

### 7. Re-run only the score integration test

```bash
cd backend && python -m pytest tests/test_score_integration.py -v
```

### 8. Build the frontend

```bash
cd frontend && yarn install && yarn build
# served by Caddy from frontend/build/ in production
```

---

## Tests

```bash
cd backend && python -m pytest -v
```

Key test files:

- `tests/test_score_integration.py` — guards the score shape, max total, and tier
  cutoffs. **If you change any weight, this file must change too.**
- `tests/test_volume_authenticity.py` — F3 sub-score math on fixtures.
- `tests/test_honeypot.py` — honeypot simulator against mocked Jupiter responses.
- `tests/test_positions.py` — positions DB + exit logic.

Top-level `backend_test.py` is a live smoke test — it expects a running server.

---

## Deploy (VM)

> **Setting up a brand-new VM?** See [`GCP_VM_HOSTING.md`](./GCP_VM_HOSTING.md)
> for a complete A-to-Z guide: VM sizing, Python venv, Caddy + HTTPS,
> CEBER bootstrap, backups, and migration steps. The section below is
> the short-form day-to-day deploy recipe for the existing VM.

The production deployment lives on the GCP VM `solana-scanner` as user
`agencyboldsights`. The service uses **systemctl, not pm2**. The Python
venv lives at `~/rugscan/venv` and `requirements.txt` is inside
`backend/`.

```bash
# SSH then:
cd ~/rugscan
git pull
source venv/bin/activate
pip install -r backend/requirements.txt   # only when deps changed
sudo systemctl restart rugscan
sudo journalctl -u rugscan -f --since '5 min ago'
```

- systemd unit: `/etc/systemd/system/rugscan.service`
- Caddy reverse-proxies `https://rugscan.<domain>` → `127.0.0.1:8000`
- Logs: `journalctl -u rugscan`

### Bootstrap CEBER history (one-off after enabling F2)

CEBER needs a backfill of rugged-cohort wallets before it can score
anything — otherwise every scan returns `insufficient_history`. Run
this once after first enabling `CEBER_ENABLED=true`, then schedule it
hourly via cron:

```bash
curl -sS -X POST "http://127.0.0.1:8000/api/admin/ceber/ingest?limit=200"
```

---

## Cross-repo wiring

```
solscanner ─POST /api/scan/bundles─▶ rugscan
                                       │
                                       └─▶ Helius / DexScreener / Jupiter

scanners/digest      ←── (rugscan is NOT wired into the digest directly;
                          alerts get into digest only via solscanner's
                          digestRecorder.js bridge)
```

- **solscanner** depends on rugscan being reachable at the URL in its
  `RUGSCAN_URL` env var. If rugscan is down, solscanner skips the rugscan check
  but still emits alerts based on its own filters.
- The **scanners** repo (base + bsc scanners) does **not** call rugscan — it has
  its own per-chain risk checks.

---

## Rules of engagement (for agents)

The owner of this repo has limited coding bandwidth. **Always**:

1. Work on a feature branch (`feat/…` or `chore/…`), never push to `main`.
2. Write clear commit messages: `<type>(<scope>): <imperative summary>` — e.g.
   `feat(score): add LP-lock duration check`.
3. Open a PR via `gh pr create`. Wait for the owner to approve before merging.
4. After merge, list the rollback command in the final reply:
   `git revert -m 1 <merge-sha>` (or `git reset --hard <prev-sha>` if not yet
   pulled to the VM).
5. **Do not** silently re-enable alerts. `ALERTS_ENABLED` and `EXITS_ENABLED`
   must stay `false` in a PR unless the owner explicitly asked.
6. **Do not** spam Telegram. Any change that increases alert volume must explain
   the new dedupe/cooldown story in the PR description.

---

## Common pitfalls

- **Variable weights are forbidden.** PR #12 removed dynamic weights for a
  reason — bringing them back will break `test_score_integration.py`. If you
  need conditional behaviour, change the per-check `status` (pass → warn), not
  the weight.
- **Volume Authenticity confidence is meaningful.** `confidence: low` or
  `unavailable` must collapse to `warn`, not `pass`. Look at how `scanner.py`
  handles `band == "unknown"` before changing.
- **Honeypot uses Jupiter quote, not a real swap.** It is a *simulation*. False
  positives happen on illiquid pairs — that's why the status is `warn` not
  `fail` when the quote API errors out.
- **Positions loop has its own Telegram bot.** Don't reuse `WATCHLIST_BOT_TOKEN`
  for exits — they go to different channels by design.
- **Cache TTLs are short for a reason.** `CACHE_TTL_SECONDS=60` matches the
  granularity of DexScreener updates. Bumping it hides freshly-rugged tokens.
- **Frontend is build-time, not SSR.** `yarn build` outputs static files that
  Caddy serves. No Node runtime in production.

---

_Last updated: PR #12 (score weights frozen) + F3 Volume Authenticity._
