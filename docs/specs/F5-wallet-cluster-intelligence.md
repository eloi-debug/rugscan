# F5 — Wallet Cluster Intelligence (WCI)

**Status:** Draft / proposal
**Author:** Eloi Iradukunda
**Created:** 2026-06-19
**Scope:** Solana only (v1) — Private repo, private API surface
**Sibling specs:** F1 BCVS · F2 CEBER · F3 CMSS · F4 MSIS

---

## 1. One-line summary

Promote bundle-analysis output (the wallets discovered by `bundle_detector.py`)
from a per-launch verdict into a **persistent threat-intelligence layer**: a
queryable database of wallet clusters whose subsequent on-chain actions feed
real-time sell-signal and market-manipulation alerts, and sharpen every other
modifier (CEBER, CMSS, MSIS, VA).

---

## 2. Why this exists

`rugscan/backend/services/bundle_detector.py` already identifies coordinated
wallet groups at launch (temporal / funding / composition / behavioural
signals, packaged as the BRI score). Today that output is discarded after the
verdict is rendered. Those wallets, however, are **persistent assets**:

- They reappear on subsequent launches by the same operator
- They produce coordinated sell signals before retail dumps
- They graduate into wash-trade rings, MEV sandwich farms, or LP-pull events
- They correlate across tokens that look unrelated by minter or contract

Capturing them once and watching them forever produces signals that no other
scanner on the market has, because the moat is **historical**, not algorithmic.

---

## 3. Goals (v1)

1. Persist every bundle discovered during a rugscan scan as a `cluster` with
   typed wallet membership and a confidence/cohesion score.
2. Track tier-1 events on cluster members in near-real-time:
   - **Coordinated sell** (≥30% of cluster members sell within 120 s)
   - **Cluster member buys a fresh launch** (cross-token early warning)
3. Surface those events through:
   - A new Telegram channel ("wallet alerts") with its own bot
   - A new section in the existing hourly digest
   - A new "Cluster Activity" card on the rugscan scan-results UI
4. Feed cluster membership back into F2 CEBER, F3 CMSS, F4 MSIS, and Volume
   Authenticity to convert heuristic checks into deterministic lookups.

## 4. Non-goals (v1, deferred to later phases)

- Multi-chain support (Base/BSC/ETH/TRON/TON/Hyperliquid) — separate module
- Wash-trade ring detection (Phase 4)
- LP-pull pre-warning (Phase 4 — requires LP-token transfer tracking)
- A standalone "Clusters" tab in the rugscan UI (Phase 4)
- Migrating storage off SQLite

---

## 5. Decisions locked in (from brainstorm 2026-06-19)

| # | Decision | Rationale |
|---|----------|-----------|
| 1 | **Solana only** for v1 | Existing bundle_detector is Solana-specific |
| 2 | **Extend the digest SQLite DB** (`scanners/digest/data/digest.db`) | Already the shared truth source between solscanner, scanners, and digest per Space rules; same VM, same backup story. Migrate to Supabase once row counts exceed ~5 M (revisit at Phase 4) |
| 3 | **Coordinated-sell threshold: ≥30% of cluster members within 120 s** | Loose first, tighten with data |
| 4 | **UI lives inside the existing rugscan frontend** | Stitch operator-console is still infancy; one app one deploy |
| 5 | **Private repo, private API** | Cluster intel is a competitive moat |

---

## 6. Data model — extends `digest.db`

Three new tables. All append-friendly; cluster scores recomputed in a periodic
job, not mutated by event writers.

### 6.1 `wci_clusters`
```sql
CREATE TABLE IF NOT EXISTS wci_clusters (
  cluster_id          TEXT PRIMARY KEY,           -- e.g. 'cl-2026-06-19-001'
  discovered_at       TEXT NOT NULL,              -- ISO 8601 UTC
  discovered_via_token TEXT NOT NULL,             -- the token mint that surfaced this cluster
  discovered_via_alert_id INTEGER,                -- FK alerts.id (nullable; bundle may pre-date alert row)
  member_count        INTEGER NOT NULL,
  funding_wallet      TEXT,                       -- common funder if detected
  bri_at_discovery    INTEGER,                    -- BRI from bundle_detector when first found
  cohesion_score      INTEGER NOT NULL DEFAULT 0, -- 0-100, re-computed weekly
  rug_rate            REAL NOT NULL DEFAULT 0,    -- fraction of cluster's tokens now <-90% from peak
  token_count         INTEGER NOT NULL DEFAULT 1, -- # of tokens this cluster has appeared on
  last_active_at      TEXT,                       -- newest tier-1 event timestamp
  notes               TEXT
);
CREATE INDEX IF NOT EXISTS idx_wci_clusters_active   ON wci_clusters(last_active_at);
CREATE INDEX IF NOT EXISTS idx_wci_clusters_cohesion ON wci_clusters(cohesion_score);
```

### 6.2 `wci_wallet_membership`
```sql
CREATE TABLE IF NOT EXISTS wci_wallet_membership (
  wallet_address  TEXT NOT NULL,
  cluster_id      TEXT NOT NULL,
  role            TEXT NOT NULL,                  -- 'funder' | 'bundler' | 'graduate' | 'sandwich'
  first_seen_at   TEXT NOT NULL,
  last_seen_at    TEXT NOT NULL,
  confidence      INTEGER NOT NULL DEFAULT 50,    -- 0-100
  PRIMARY KEY (wallet_address, cluster_id),
  FOREIGN KEY (cluster_id) REFERENCES wci_clusters(cluster_id)
);
CREATE INDEX IF NOT EXISTS idx_wci_mem_wallet  ON wci_wallet_membership(wallet_address);
CREATE INDEX IF NOT EXISTS idx_wci_mem_cluster ON wci_wallet_membership(cluster_id);
```

A wallet **can belong to multiple clusters** (cross-operator overlaps surface
naturally as duplicate rows with different `cluster_id`s).

### 6.3 `wci_wallet_events`
```sql
CREATE TABLE IF NOT EXISTS wci_wallet_events (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  wallet_address  TEXT NOT NULL,
  event_type      TEXT NOT NULL,                  -- 'buy' | 'sell' | 'transfer_out' | 'new_token_buy' | 'lp_action'
  token_address   TEXT,                           -- nullable for pure SOL transfers
  amount_usd      REAL,
  block_time      TEXT NOT NULL,                  -- ISO 8601 UTC
  tx_signature    TEXT NOT NULL UNIQUE,
  signal_tier     INTEGER NOT NULL DEFAULT 3,     -- 1/2/3 per F5 §7 ranking
  raw_event       TEXT                            -- JSON blob for forensics
);
CREATE INDEX IF NOT EXISTS idx_wci_events_wallet ON wci_wallet_events(wallet_address, block_time);
CREATE INDEX IF NOT EXISTS idx_wci_events_token  ON wci_wallet_events(token_address, block_time);
CREATE INDEX IF NOT EXISTS idx_wci_events_tier   ON wci_wallet_events(signal_tier, block_time);
```

### 6.4 Storage growth budget

- 1 000 watched wallets × ~10 signal-grade events/day = 10 k rows/day = ~3.6 M rows/year
- SQLite handles this comfortably with the indexes above
- Pruning policy: keep `signal_tier <= 2` indefinitely, drop `tier=3` rows
  older than 90 days via a nightly job

---

## 7. Signal taxonomy

Reproduced here so callers reference a single source of truth.

### Tier 1 — High-conviction, act-now (alert immediately)
1. **Coordinated sell** — ≥30% of a cluster's members sell the bundled token
   within 120 s (configurable per `WCI_COORD_SELL_PCT`, `WCI_COORD_SELL_WINDOW_S`)
2. **Largest-wallet first sell** — the cluster's `funding_wallet` or top-balance
   member sells any amount of the bundled token
3. **Cluster member on a new launch** — a wallet with cluster membership shows
   up in the early-buyer list (≤2 blocks) of a token rugscan has not yet
   classified → emit pre-scan warning
4. **Bundle-adjacent funding** — `funding_wallet` deposits SOL into wallet B,
   and B buys a fresh launch within 30 min → B graduates to `bundler` role on
   that cluster with `confidence=40` (low until corroborated)

### Tier 2 — Pattern recognition (re-score, don't alert)
5. Identity rotation (operator graduates to a new cluster)
6. Cross-token cluster overlap (≥3 shared wallets between two clusters → merge)
7. Time-of-day fingerprint (per-cluster activity histogram)
8. Repeat-rugger graduation (wallet in 5+ clusters, each token now <-90% → role
   upgraded to permanent `rugger`, max confidence)

### Tier 3 — Long-tail enrichment (Phase 4)
9. Wash-trade rings
10. Pump coordination on third-party tokens
11. Sandwich-farm graduates (MSIS feed)
12. LP-pull preparation

v1 ships **Tier 1.1 and Tier 1.3 only**. The rest stay in the DB schema but
are not actively alerted.

---

## 8. Architecture

```
                  ┌────────────────────────────────────┐
   New token  →   │ rugscan bundle_detector (existing) │
                  └──────────────┬─────────────────────┘
                                 │ writes cluster + members
                                 ▼
                  ┌──────────────────────────────┐
                  │  digest.db (extended schema) │
                  └──────────────┬───────────────┘
                                 │ reads watch list
        ┌────────────────────────┼────────────────────────────┐
        ▼                        ▼                            ▼
  WCI watcher daemon     Periodic cohesion-scorer     solscanner cross-check
  (new node service)     (cron, nightly)              (existing process,
   • Helius webhook +                                  added hook)
     poll fallback
   • detects coord_sell      Updates cohesion_score,    On each new-token
   • writes wallet_events    rug_rate, token_count      alert, query
   • emits Telegram alert    on each cluster            wci_wallet_membership
     to WCI bot/channel                                 for early buyers
```

### 8.1 New service: `scanners/wci/`
Lives in the `scanners` monorepo (same VM, same DB, same systemctl pattern).
- `wci/src/watcher.js` — long-running daemon, Helius webhook receiver + poller
- `wci/src/scorer.js` — periodic cohesion/rug-rate recomputer
- `wci/src/telegram.js` — alert sender (new bot, new channel)
- `wci/scanner-wci-watcher.service` — systemd unit (long-running)
- `wci/scanner-wci-scorer.service` + `.timer` — daily at 03:30 UTC

### 8.2 rugscan backend additions
- New helper `backend/services/wci_writer.py` — single function `persist_cluster(bundle_result, token_mint, alert_id)` called at the end of `bundle_detector.detect_bundles()` whenever BRI ≥ a configurable floor (default 35)
- New endpoint `GET /api/wci/cluster-activity/:token` — returns cluster overlap + recent tier-1 events for the Scan UI's new card
- New endpoint `GET /api/wci/wallet/:address` — returns cluster memberships + event timeline (admin/debug)

### 8.3 rugscan frontend additions
- New component: `frontend/src/components/ClusterActivityCard.jsx`
- Renders below the 2×2 modifier grid in the Scan results page
- Shows: cluster overlap with early buyers, cohesion score, rug rate, last
  active timestamp, and most recent tier-1 events on the cluster

---

## 9. How F5 sharpens F1–F4 (and VA)

| Modifier | Today | After F5 |
|----------|-------|----------|
| F1 BCVS | Per-launch velocity heuristic | Unchanged (BCVS is curve-shape, not wallet-based) |
| F2 CEBER | Heuristic check on early-buyer recurrence cohort | Joins on `wci_wallet_membership` — any tracked bundler in early buyers ⇒ auto-FAIL band |
| F3 CMSS | Mint-pattern similarity | Adds early-buyer overlap: 2 tokens sharing ≥5 cluster members are flagged as same operator regardless of minter delta |
| F4 MSIS | MEV sandwich heuristic | Adds known-sandwicher wallet list from `wci_wallet_membership WHERE role='sandwich'` |
| VA | Wash-trade heuristic | Adds direct cluster-internal trade detection (Phase 4) |

These integrations are **read-only joins** — no F5 → F2/F3/F4 write
dependencies, so F5 can fail without breaking existing scans.

---

## 10. Configuration surface

All new env vars (added to `digest/.env` since the WCI service lives next to digest):

```
# Required for the watcher daemon
WCI_HELIUS_WEBHOOK_SECRET=<shared secret with Helius>
WCI_HELIUS_API_KEY=<reuse existing HELIUS_API_KEY or scoped key>
TELEGRAM_WCI_BOT_TOKEN=<new bot from BotFather>
TELEGRAM_WCI_CHAT_ID=<new private channel>

# Tunables (sane defaults)
WCI_COORD_SELL_PCT=30
WCI_COORD_SELL_WINDOW_S=120
WCI_MIN_BRI_TO_PERSIST=35
WCI_MAX_WATCHED_WALLETS=500          # webhook tier; rest fall back to polling
WCI_POLL_INTERVAL_S=180              # for non-webhook wallets
WCI_PRUNE_TIER3_AFTER_DAYS=90
```

---

## 11. Risks & mitigations

| Risk | Mitigation |
|------|------------|
| Helius webhook cost explosion as watch list grows | Two-tier: webhook top 500 by `cohesion_score`, poll the rest every 3 min |
| False-positive cluster expansion (innocent SOL transfer flagged as bundle-adjacent) | Confirmation rule: Tier 1.4 only fires when the receiving wallet *also* buys a fresh launch within 30 min — without that, `confidence` stays at 40 (not yet alertable) |
| Bot-service wallets (Trojan, BonkBot, Photon copy-trades) polluting the DB | Pre-launch deny-list of known bot programs/wallets in `wci/data/known_bots.json`. Activity from these addresses never writes membership rows |
| Storage growth | Tier-3 prune job; partition by month at 5 M rows |
| Wallet rotation defeats per-address tracking | Cluster-level scoring (`funding_wallet`, time-of-day fingerprint) survives rotation; identity-graduation event (Tier 2.5) explicitly tracks operator migration |
| Telegram spam if a cluster has many events | Alert deduplication: at most one tier-1 alert per cluster per 10-min window; subsequent events merged into the next batch |

---

## 12. Phased delivery

Each phase is a discrete PR with rollback steps.

### Phase 1 — Persistence only (no alerts)
- DB schema migration in `digest.db`
- `wci_writer.py` integrated into `bundle_detector.detect_bundles()`
- New endpoint `GET /api/wci/cluster-activity/:token` (read-only)
- Run 2 weeks in production to build a baseline corpus
- **Success metric:** ≥50 clusters persisted, ≥500 wallets tagged, zero
  bundle_detector latency regression (>200 ms added)

### Phase 2 — Tier-1 alerts (1.1 + 1.3)
- `scanners/wci/` service: watcher + telegram
- New bot + Telegram channel ("WCI Alerts")
- Coordinated-sell detection (Tier 1.1)
- Cluster-member-on-new-launch detection (Tier 1.3) — hooked into solscanner
- New env vars added to `digest/.env`
- systemd units + GCP_VM_HOSTING.md walk-through
- **Success metric:** ≥1 true-positive tier-1 alert per day, false-positive
  rate <30%

### Phase 3 — Feedback into modifiers + UI
- `services/ceber.py` joins on `wci_wallet_membership` for auto-FAIL band
- `services/msis.py` adds known-sandwicher list
- F3 CMSS adds early-buyer overlap signal
- Frontend `ClusterActivityCard` component below modifier grid
- Hourly digest gets a new "Wallet alerts in window" section (only when present)
- **Success metric:** CEBER FAIL rate on repeat-operator tokens >90%; UI card
  surfaces on ≥20% of scanned tokens (proves cluster DB has useful coverage)

### Phase 4 — Long-tail signals (Tier 2 + Tier 3)
- Cluster scorer: cohesion / rug-rate / time-of-day
- Identity-rotation detection (Tier 2.5)
- Wash-trade ring detection (Tier 3.9) → feeds VA directly
- Standalone "Clusters" tab in the frontend
- Migration to Postgres/Supabase if row count > 5 M
- **Success metric:** TBD after Phase 3 telemetry

---

## 13. Open questions for next iteration

These do not block Phase 1 but should be answered before Phase 2:

1. Should Tier 1 alerts include the *list* of selling wallets, or just the
   cluster id + count? (Brevity vs forensics trade-off; Eloi's spam rule says
   compact by default.)
2. Do we want a "panic button" — manual UI action to escalate a cluster to
   permanent `rugger` role even without 5 confirmed rugs?
3. Should the cluster scorer also down-weight clusters whose tokens recover?
   (Defaults to no — once a bundler, always a bundler.)
4. Helius webhook resilience: if the watcher daemon is down for >5 min, do we
   replay missed events via Helius enhanced-transactions, or accept the gap?

---

## 14. Naming / glossary additions

For the Space-level naming rules:

- **WCI** = Wallet Cluster Intelligence (NOT "Wallet Cluster Index")
- **Cluster** = a persistent group of wallets with shared funding, temporal
  sync, and/or behavioural signature, identified at launch by `bundle_detector`
- **Cohesion score** = 0-100, how tightly a cluster's members co-act over time;
  re-computed nightly
- **Rug rate** = fraction of tokens this cluster has appeared on that are now
  <-90% from peak (the operator-quality proxy)
- **Bundle-adjacent** = a wallet funded by a known cluster member but not yet
  confirmed to act on a fresh launch (confidence=40, not alertable)

---

## 15. Rollback for Phase 1 (when implemented)

```bash
# revert the bundle_detector hook
cd ~/rugscan && git revert <merge-sha>
sudo systemctl restart rugscan

# (optional) drop the new tables if you want a clean slate
python3 - <<'PY'
import sqlite3
con = sqlite3.connect('/home/agencyboldsights/scanners/digest/data/digest.db')
for tbl in ('wci_wallet_events','wci_wallet_membership','wci_clusters'):
    con.execute(f'DROP TABLE IF EXISTS {tbl};')
con.commit()
PY
```

No data loss to alerts/token_snapshots/etc — F5 tables are independent.

---

_End of spec. Phase 1 PR will implement §6 schema + §8.2 writer + §8.3 read-only API only._
