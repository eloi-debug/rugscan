# Phase 1 — Multi-chain refactor

This phase restructures the Solana-only scanner into a **chain-agnostic core**
plus **pluggable per-chain adapters**, without changing any Solana behavior. No
new runtime dependencies were added. The systemd service contract and `.env`
variable names are unchanged.

## What moved where

```
backend/
  core/                 # chain-agnostic
    scoring.py          # the 0-100 risk engine (RiskCheck, CHECK_FULL_WEIGHTS,
                        #   compute_risk) — MOVED verbatim from services/scanner.py
    dexscreener.py      # DexScreener + Jupiter helpers (_get_json,
                        #   fetch_dexscreener, fetch_jupiter) — MOVED from scanner.py
    cache.py            # optional short-TTL SQLite result cache (STUB, not wired)
    api.py              # canonical multi-chain router: GET /scan?chain=&token=
  adapters/
    base.py             # ChainAdapter interface (ABC) + StubAdapter + registry
    solana.py           # real adapter — delegates to services.scanner
    evm.py              # stubs: Ethereum, Base, BSC, Robinhood (config populated)
    tron.py             # stub (config populated)
    ton.py              # stub (config populated)
    hyperliquid.py      # stub (config populated)
  services/             # unchanged Solana implementation (scanner + sub-analyzers)
  server.py             # unchanged legacy /api/* routes + new router mounted
```

### Backward-compatibility strategy

The scoring engine and the DexScreener/Jupiter helpers were physically moved
into `core/`, but `services/scanner.py` **re-imports** them, so every existing
symbol still resolves at its old path:

- `scanner.compute_risk`, `scanner.RiskCheck`, `scanner.CHECK_FULL_WEIGHTS`
- `scanner.fetch_dexscreener`, `scanner.fetch_jupiter`, `scanner._get_json`
- `scanner.DEXSCREENER_BASE`, `scanner.JUPITER_V2_SEARCH`

RPC internals that tests monkeypatch (`scanner._post_rpc`,
`scanner.RPC_ENDPOINTS`, `scanner.fetch_deployer_history`, …) were deliberately
**left in place** in `services/scanner.py`; they are Solana-specific and moving
them would risk breaking behavior and the existing test suite.

## API change

- **New canonical route:** `GET /scan?chain=<chain>&token=<address>`
  - `chain` defaults to `solana` when omitted, so existing callers are unaffected.
  - Solana runs the exact legacy code path (`scanner.scan_mint`) → identical output.
  - Known-but-unimplemented chains (`base`, `bsc`, `eth`, `robinhood`, `tron`,
    `ton`, `hyperliquid`) return **HTTP 501** with a clear JSON body.
  - Unknown chains also return **HTTP 501** (`error: unknown_chain`) and list
    what is supported.
- **New helper route:** `GET /chains` → `{supported, known}`.
- **Legacy routes unchanged:** all existing `/api/*` endpoints (`/api/scan`,
  `/api/scan/bundles`, `/api/bundles/{mint}`, watchlist, positions, alerts,
  telegram) behave exactly as before.

## The adapter interface (`adapters/base.py`)

Every chain implements `ChainAdapter`. Methods return normalized JSON-able
dicts that the scoring engine consumes:

| Method | Returns (normalized) |
| --- | --- |
| `token_meta(address)` | `name, symbol, decimals, supply, total_holders` |
| `ownership_authorities(address)` | Solana: `mint_authority, freeze_authority` · EVM: `owner_renounced, mint_callable, upgradeable_proxy` |
| `holders(address, limit)` | `holders: [{address, amount, pct, label, is_lp, is_insider}]` |
| `liquidity(address)` | `liquidity_usd, pool_reserves, lp_locked, lp_burned` |
| `honeypot_sim(address)` | `buy_ok, sell_ok, tax_buy, tax_sell` |
| `bundle_check(address)` | same-block multi-buy count / amounts |
| `deployer_history(address)` | `prior_deployments, funded_by, time_on_chain` |
| `wash_trade(address)` | wash-trade band / signals |
| `scan(address, **kwargs)` | full normalized report incl. the `risk` block |

Stub adapters subclass `StubAdapter`, which raises `NotImplementedError` from
every method but still carries a populated `CONFIG` table and registers itself,
so the API can answer with a clean 501 rather than a fake result.

## How to add a new adapter

1. Create `adapters/<chain>.py`.
2. Subclass `ChainAdapter` (full impl) or `StubAdapter` (config-only), set
   `chain`, `display_name`, `CONFIG`, and — for a real adapter — `IMPLEMENTED = True`.
3. Decorate the class with `@register` so it lands in the registry.
4. Add a side-effect import in `adapters/__init__.py`.
5. Implement the eight methods so they emit the normalized report keys the
   scoring engine reads (`mint_info`, `metadata`, `holders`, `dexscreener`,
   `lp_burn`, `deployer`/`deployer_history`, `honeypot`, `volume_authenticity`,
   `bundles`, `jupiter`, `risk_modifiers`). `scan()` should assemble that dict
   and call `core.scoring.compute_risk(report)`.
6. No routing changes needed — `/scan?chain=<chain>` resolves via the registry.

## Score semantics

The engine produces a **0-100** score (`max_score: 100`) plus `base_score`,
`modifier_penalty`, `coverage`, per-check breakdown, and the MSIS×VA combined
cap fields. (The Phase-1 spec's "0-145" figure was an out-of-date recollection;
the live rubric is 0-100 and was preserved exactly.) Keeping the engine in
`core/` means this 0-100 rubric will mean the same thing for every future chain.

## Robinhood Chain (wired into `adapters/evm.py` config)

- Chain ID `4663` (mainnet), `46630` (testnet); native gas ETH; Arbitrum L2, EVM.
- Alchemy RPC `https://robinhood-mainnet.g.alchemy.com/v2/{API_KEY}`;
  public RPC `https://rpc.mainnet.chain.robinhood.com`.
- Explorer/holders via Blockscout `https://robinhoodchain.blockscout.com`.
- DEX: Uniswap. DexScreener/GoPlus may not index it yet (`market_data_indexed: False`).
- Phase-2 TODO recorded in `CONFIG["official_token_allowlist"]`: distinguish
  official Robinhood tokenized-stock tokens from impersonating deploys (top scam
  vector on this chain).

## Verification

- Golden before/after diff of `compute_risk` over clean / rug / thin fixtures:
  **byte-identical**.
- Scoring suites pass: `test_score_integration.py`, `test_deployer_history_parse.py`,
  `test_rpc_failover.py` (39 passed).
- Full suite unchanged vs. baseline (153 passed; 22 pre-existing failures are
  unrelated async/sqlite infra gaps present before this refactor).
- New route smoke-tested: default chain → solana; bad address → 400; stub
  chains and unknown chains → 501; `/chains` → 200.

# Phase 2 — Robinhood Chain EVM adapter

Turns `adapters/evm.py` from a config-only stub into a working adapter for
**Robinhood Chain** (chain ID `4663`), so `GET /scan?chain=robinhood&token=<addr>`
returns a real 0-100 score using the **same rubric** as Solana. The other EVM
rows (`eth`, `base`, `bsc`) remain config-only stubs (`IMPLEMENTED = False`).

No new runtime dependency beyond `requests` (already installed transitively;
now pinned in `requirements.txt`). No web3.py — the adapter talks raw JSON-RPC.

## New module: `core/rpc.py`

Chain-agnostic, dependency-free (stdlib + `requests`) EVM transport:

- `EthRpc` — single-endpoint JSON-RPC client with a per-provider
  rate-limit/retry queue mirroring `core.dexscreener._get_json` (min
  inter-request spacing + exponential backoff on 429/5xx). Exposes
  `eth_call` / `eth_get_storage_at` / `eth_get_code` / `eth_block_number` /
  `eth_get_logs` (auto-paged in Alchemy-safe ≤450-block chunks, capped at 40
  chunks) and a fail-soft `call_batch`.
- `Blockscout` — thin GET wrapper over the free Blockscout REST base (v2
  endpoints + legacy `?module=` endpoints) with the same retry queue.
- A hand-rolled ABI codec (`enc_*`/`dec_*`) plus the ERC20/Uniswap function
  **selectors** and event **topics** as constants. They are hardcoded because
  Ethereum uses the original Keccak-256, which the stdlib `hashlib` does not
  implement (`sha3_256` is the incompatible NIST variant); rather than add a
  keccak dependency we pin the handful of 4-byte selectors / 32-byte topics we
  need — they are protocol constants and never change.

## Adapter behavior (`adapters/evm.py`)

`CONFIG` is now keyed by chain slug; only `robinhood` is `IMPLEMENTED`. The
eight `ChainAdapter` methods are implemented against JSON-RPC + Blockscout and
emit the **same normalized report keys** the scoring engine reads:

- `token_meta` — name/symbol/decimals/supply via `eth_call` (dynamic-string
  and legacy bytes32 tolerant).
- `ownership_authorities` — `owner()`/`getOwner()`, EIP-1967 proxy admin/impl
  storage slots (upgradeable detection), and a `mint(...)` bytecode-selector
  heuristic. Mapped into `mint_info.mint_authority` / `freeze_authority` so the
  existing mint/freeze checks fire unchanged.
- `holders` — Blockscout holder list → `holders[{amount}]` for the top-holder
  concentration check.
- `liquidity` — Uniswap V2 `getPair` / V3 `getPool`, `getReserves`, WETH-side
  reserve valued at ETH price → `dexscreener.total_liquidity_usd`; LP burn via
  pair `balanceOf(dead)` / total supply → `lp_burn`.
- `honeypot_sim` — buy sim (`swapExactETHForTokens` `eth_call` with value) +
  sell sim (`transfer` `eth_call`), plus a `getAmountsOut` round-trip loss as a
  tax proxy → `honeypot.verdict` (consumed by `services.honeypot.honeypot_check_payload`).
- `bundle_check` / `deployer_history` / `wash_trade` — best-effort from
  `eth_getLogs` swap/transfer topics + Blockscout txlist.

### Robinhood RWA signal (top scam vector on this chain)

- Allowlisted **official** tokenized-stock tokens (`CONFIG["robinhood"]["official_tokens"]`)
  get their upgradeable-proxy / live-owner / mint penalties **relaxed** — these
  are legitimately upgradeable custodial RWAs, so `mint_info` authorities are
  nulled and the `is_official_rwa` signal is set.
- A non-allowlist token whose **symbol matches a known stock ticker**
  (TSLA/NVDA/AAPL/…) is flagged `rwa_impersonation` and takes a heavy
  `risk_modifiers` penalty (45), because impersonating an official RWA is the
  dominant scam pattern here.
- Both signals are surfaced under `report["evm_signals"]`.

## New environment variables

- `ALCHEMY_API_KEY` — Robinhood Chain Alchemy RPC key. Without it the adapter
  falls back to the public RPC. **Solana env var names are unchanged.**
- `BLOCKSCOUT_API_KEY` — optional; raises Blockscout free-tier rate limits.
- `EVM_ETH_PRICE_USD` — override ETH price used to value WETH-side liquidity
  (defaults to a built-in constant; also used to make tests deterministic).
- `EVM_SCAN_CACHE_TTL` — result-cache TTL in seconds (default 300).
- `EVM_LOG_CHUNK` (default 450) / `EVM_MAX_LOG_CHUNKS` (default 40) — tune
  `eth_getLogs` paging.

## Known limitation — honeypot sim

The honeypot sell check is an `eth_call` simulation (not a real signed sell), so
it detects **hard** sell blocks (reverting `transfer`, blacklists) and gross
transfer taxes via the round-trip-loss proxy, but cannot catch dynamic
sender-conditional taxes or block-height/holder-count gated traps that only
trigger on a mined transaction. Treated as best-effort; a clean sim is *not* a
guarantee of sellability.

## Verification

- **Solana behavior identical.** Golden `compute_risk` diff over clean / rug /
  thin fixtures byte-identical; scoring suites still pass. Full suite:
  **163 passed, 1 skipped, 22 failed** — the 22 failures are the exact
  pre-existing async/sqlite infra gaps from the Phase-1 baseline (no Solana or
  scoring regressions; 10 new EVM tests added on top of the prior 153 passing).
- New hermetic tests (`tests/test_evm_adapter.py`) monkeypatch the JSON-RPC and
  Blockscout transports (no network): ABI-codec round-trips, official RWA
  (relaxed), impersonation scam (heavy penalty), normal memecoin, honeypot
  (sell blocked), clean token (high score), cache hit, invalid address, stub
  chains not implemented. A `@pytest.mark.live` smoke test runs only when
  `ALCHEMY_API_KEY` is set.
- `GET /chains` reports `robinhood` supported; `eth`/`base`/`bsc` stubbed.
