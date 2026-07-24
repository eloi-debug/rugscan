# Rugscan — Changelog

## Phase 2.5 — Multi-chain Frontend (2026-07-24)

### Frontend changes (`frontend/`)

**Chain selector** (`components/ChainSelector.js`)
- New dropdown populated dynamically from `GET /chains`.
- Supported chains (currently `solana`, `robinhood`) are enabled and selectable.
- Known-but-unimplemented chains (`eth`, `base`, `bsc`, `tron`, `ton`, `hyperliquid`) are rendered disabled with a "coming soon" tooltip.
- Defaults to `solana` on first load.
- Chain dot color-coded per chain identity.

**API layer** (`lib/api.js`)
- Added `scanToken(tokenAddress, chain = "solana")` — canonical multi-chain scan via `GET /scan?chain=<slug>&token=<addr>`.
- Added `fetchChains()` — calls `GET /chains` with simple in-memory cache (`bustChainsCache()` to reset).
- Legacy `scanMint()` kept intact for backward compatibility.

**Token input validation** (`lib/chainValidation.js`)
- `validateTokenAddress(value, chain)` — returns `null` if valid, error string if not.
- Solana: base58 pattern, 32–44 chars.
- EVM chains (`robinhood`, `eth`, `base`, `bsc`): `0x` + 40 hex chars, case-insensitive.
- `MintScanner` uses this for inline validation; Scan button disabled until valid.

**RWA signal UI** (`components/RwaSignals.js`)
- `<RwaSignals evmSignals={...} />` reads the `evm_signals` block from scan responses.
- `is_official_rwa=true` → green "Official RWA — tokenized stock" badge near token header.
- `rwa_impersonation=true` → prominent red/amber banner above check cards warning of scam.
- Renders nothing when `evm_signals` is absent (Solana and future non-EVM chains).

**Defensive card rendering** (`App.js`)
- `HoneypotCard` gated behind `report?.honeypot` presence check.
- `HoldersTable` gated behind `report?.holders?.length`.
- `DeployerCard` gated behind `report?.deployer || report?.deployer_history`.
- `BundleAnalysisCard` shown for Solana only (uses Solana-specific `/bundles` endpoint).
- All `risk_modifiers.*` cards already gated — no change needed.

**Recent scans** (`lib/recent.js`, `components/RecentScansDrawer.js`)
- `saveRecent` now persists a `chain` field alongside each entry (storage key bumped to `v2`).
- `RecentScansDrawer` shows a chain chip (colored dot + label) per entry.
- `onPick` callback passes `(token, chain)` — App re-runs scan on the correct chain.

**App.js**
- `chain` state drives the entire scan flow; `onChainChange` resets report + error.
- URL param support: `?token=<addr>&chain=<slug>` (also accepts legacy `?mint=`).
- `TopBar` badge shows active chain; `Footer` shows chain-appropriate RPC/DEX footnote.
- Hero heading and subtext are chain-aware.

### Tests
- `frontend/src/__tests__/phase25.test.js` covers:
  1. `ChainSelector` renders supported/disabled chains from mocked `/chains`.
  2. `scanToken` in `api.js` sends the `chain` param correctly.
  3. `validateTokenAddress` for both Solana and EVM addresses.
  4. `RwaSignals` impersonation banner and official badge rendering.

---

## Phase 2 — Robinhood Chain EVM Adapter (merged PR #26)

- Implemented `backend/adapters/evm.py` for Robinhood Chain (chain ID 4663).
- New `backend/core/rpc.py` — dependency-free EVM JSON-RPC + Blockscout transport.
- All 8 adapter methods emit the existing report schema.
- RWA signal: official-token allowlist + impersonation detection.
- New env vars: `ALCHEMY_API_KEY`, `BLOCKSCOUT_API_KEY` (optional), `EVM_*` overrides.

## Phase 1 — Chain-agnostic Core + Adapters (merged PR #25)

- Refactored Solana-only rugscan into chain-agnostic core + pluggable adapter system.
- `backend/core/`: `scoring.py`, `dexscreener.py`, `cache.py`, `api.py`.
- `backend/adapters/`: `base.py` (ABC + registry), `solana.py` (real), stubs for evm/tron/ton/hyperliquid.
- API: `GET /scan?chain=<slug>&token=<addr>`, `GET /chains`.
