"""Chain-agnostic core for the multi-chain rug scanner.

This package holds everything that does NOT depend on a specific chain:
  * scoring.py     — the normalized 0-100 risk scoring engine
  * dexscreener.py — DexScreener / Jupiter market-data helpers
  * cache.py       — optional short-TTL result cache (SQLite)
  * api.py         — the canonical multi-chain FastAPI router (/scan)

Chain-specific logic lives in the sibling ``adapters`` package. See
backend/CHANGES.md for the Phase 1 refactor rationale and how to add a
new adapter.
"""
