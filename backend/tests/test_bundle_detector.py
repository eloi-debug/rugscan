"""Hermetic tests for bundle_detector (B10 / F14/F15).

No network. We drive analyze_bundles with a fake SharedRpc whose `.call`
returns scripted getSignaturesForAddress / getTransaction responses, so we can
assert:
  * the wallet_cap actually bounds how many wallets get enriched,
  * a synthetic coordinated cluster (shared funder + tight first-tx times)
    scores HIGH / VERY_HIGH,
  * an uncoordinated set (distinct funders, spread-out times) stays LOW,
  * the single-pass enrichment derives first-tx-time, tx-count AND funder from
    one signature walk.

Run with:
    cd backend && python3 -m tests.test_bundle_detector
"""
from __future__ import annotations

import os
import sys
import traceback

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services import bundle_detector as bd  # noqa: E402


# ---------------------------------------------------------------------------
# Fake RPC
# ---------------------------------------------------------------------------

class FakeRpc:
    """Scripts per-wallet behaviour.

    wallets: { address: {"first_time": int, "funder": str, "n_sigs": int} }
    Each wallet's oldest signature is f"{addr}-oldest"; getTransaction on it
    returns a tx whose first signer (other than the wallet) is the funder.
    """

    def __init__(self, wallets):
        self.wallets = wallets
        self.calls = []

    def call(self, method, params):
        self.calls.append((method, tuple(map(str, params))))
        if method == "getSignaturesForAddress":
            addr = params[0]
            spec = self.wallets.get(addr)
            if not spec:
                return []
            # Single page (< 1000) so the walk stops immediately. The oldest
            # (last) sig carries the wallet's first blockTime.
            n = spec.get("n_sigs", 1)
            sigs = [{"signature": f"{addr}-s{i}", "blockTime": spec["first_time"] + i}
                    for i in range(n)]
            # Oldest must be last in the returned (newest-first) page.
            sigs = list(reversed(sigs))
            return sigs
        if method == "getTransaction":
            sig = params[0]
            addr = sig.rsplit("-s", 1)[0]
            spec = self.wallets.get(addr)
            funder = spec["funder"] if spec else None
            return {
                "transaction": {
                    "message": {
                        "accountKeys": [
                            {"pubkey": addr, "signer": True},
                            {"pubkey": funder, "signer": True},
                        ]
                    }
                }
            }
        return None


def _holders(addrs, pct=1.0):
    return [{"address": a, "label": "wallet", "pct": pct, "amount": 1000} for a in addrs]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_wallet_cap_bounds_enrichment():
    addrs = [f"W{i}" for i in range(10)]
    base = 1_700_000_000
    rpc = FakeRpc({a: {"first_time": base, "funder": "F1", "n_sigs": 1} for a in addrs})
    bd.analyze_bundles(_holders(addrs), token_supply=1_000_000, rpc=rpc, wallet_cap=3)
    # Only 3 wallets should have been enriched → 3 getTransaction calls.
    tx_calls = [c for c in rpc.calls if c[0] == "getTransaction"]
    assert len(tx_calls) == 3, f"expected 3 enriched wallets, got {len(tx_calls)}"


def test_coordinated_cluster_scores_high():
    # 5 wallets, same funder, first-tx times within a tight window.
    addrs = [f"C{i}" for i in range(5)]
    base = 1_700_000_000
    rpc = FakeRpc({a: {"first_time": base + i, "funder": "RUG_FUNDER", "n_sigs": 2}
                   for i, a in enumerate(addrs)})
    out = bd.analyze_bundles(_holders(addrs, pct=3.0), token_supply=1_000_000,
                             rpc=rpc, wallet_cap=10)
    assert out["total_clusters"] >= 1, out
    top = out["clusters"][0]
    assert top["tier"] in ("HIGH", "VERY_HIGH"), top
    assert top["top_funder"] == "RUG_FUNDER", top
    assert out["status"] != "UNCOORDINATED", out


def test_uncoordinated_set_stays_low():
    # Distinct funders, first-tx times spread far apart (> temporal window).
    addrs = [f"U{i}" for i in range(5)]
    base = 1_700_000_000
    rpc = FakeRpc({a: {"first_time": base + i * 100_000, "funder": f"F{i}", "n_sigs": 1}
                   for i, a in enumerate(addrs)})
    out = bd.analyze_bundles(_holders(addrs), token_supply=1_000_000,
                             rpc=rpc, wallet_cap=10)
    # No shared funder and no temporal grouping → no clusters at all.
    assert out["total_clusters"] == 0, out
    assert out["status"] == "UNCOORDINATED", out


def test_single_pass_enrichment_fields():
    rpc = FakeRpc({"X": {"first_time": 1234567, "funder": "FUND", "n_sigs": 4}})
    info = bd._enrich_wallet(rpc.call, "X")
    assert info["first_tx_time"] == 1234567, info
    assert info["funder"] == "FUND", info
    assert info["tx_count"] == 4, info
    # One signature walk (single page) + one getTransaction = 2 RPC calls.
    assert len(rpc.calls) == 2, rpc.calls


def test_fewer_than_two_wallets_is_empty():
    rpc = FakeRpc({"A": {"first_time": 1, "funder": "F", "n_sigs": 1}})
    out = bd.analyze_bundles(_holders(["A"]), token_supply=1_000_000, rpc=rpc)
    assert out["status"] == "INSUFFICIENT_DATA", out


TESTS = [
    test_wallet_cap_bounds_enrichment,
    test_coordinated_cluster_scores_high,
    test_uncoordinated_set_stays_low,
    test_single_pass_enrichment_fields,
    test_fewer_than_two_wallets_is_empty,
]


def main():
    print("Running bundle_detector tests...")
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
    print("\nALL TESTS PASSED ✓")


if __name__ == "__main__":
    main()
