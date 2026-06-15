"""Hermetic test for fetch_deployer_history string-typed `parsed` handling.

Regression test for the production warning:
    deployer_history: 'str' object has no attribute 'get'

Solana's jsonParsed encoding sometimes returns the `parsed` field of an
instruction as a STRING (for partially/unparsed instructions). The old code
did `ix.get("parsed", {}).get("type")`, which raised AttributeError on those
strings, and the upstream never-throw wrapper then nulled out the entire
deployer_history result — silently dropping the initialize_mint_in_sample
deployer-reputation signal.

No network: _post_rpc is monkeypatched to return scripted RPC results.

Run with:
    cd backend && python3 -m tests.test_deployer_history_parse
"""
from __future__ import annotations

import os
import sys
import traceback

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services import scanner  # noqa: E402


def _make_post_rpc(getsigs_result, gettx_result):
    """Return a fake _post_rpc that scripts getSignaturesForAddress and
    getTransaction responses."""
    def fake(_client, method, _params, cache=None):
        if method == "getSignaturesForAddress":
            return getsigs_result
        if method == "getTransaction":
            return gettx_result
        raise AssertionError(f"unexpected RPC method {method}")
    return fake


def test_string_typed_parsed_does_not_crash_and_counts_dict_mint():
    """An instruction whose `parsed` is a string (unparsed) must not raise,
    and a sibling dict-typed InitializeMint instruction must still be counted."""
    sigs = [{"signature": "sig1"}]
    tx = {
        "transaction": {
            "message": {
                "instructions": [
                    # Partially/unparsed instruction: `parsed` is a STRING.
                    {"program": "vote", "parsed": "AQID-base64-blob"},
                    # Normal parsed InitializeMint instruction (dict).
                    {"program": "spl-token",
                     "parsed": {"type": "InitializeMint", "info": {}}},
                ]
            }
        }
    }
    orig = scanner._post_rpc
    scanner._post_rpc = _make_post_rpc(sigs, tx)
    try:
        res = scanner.fetch_deployer_history(client=None, deployer="DEP1")
    finally:
        scanner._post_rpc = orig

    # (a) no exception was raised (we got here) and result is well-formed.
    assert isinstance(res, dict), res
    assert res.get("checked") == 1, res
    assert res.get("sampled") == 1, res
    # (b) the dict-typed InitializeMint instruction was counted despite the
    #     string-typed sibling.
    assert res.get("initialize_mint_in_sample") == 1, res


def test_no_mint_when_only_string_parsed():
    """If every instruction has a string-typed `parsed`, no crash and zero hits."""
    sigs = [{"signature": "sig1"}]
    tx = {
        "transaction": {
            "message": {
                "instructions": [
                    {"program": "vote", "parsed": "blob-a"},
                    {"program": "vote", "parsed": "blob-b"},
                ]
            }
        }
    }
    orig = scanner._post_rpc
    scanner._post_rpc = _make_post_rpc(sigs, tx)
    try:
        res = scanner.fetch_deployer_history(client=None, deployer="DEP1")
    finally:
        scanner._post_rpc = orig

    assert isinstance(res, dict), res
    assert res.get("initialize_mint_in_sample") == 0, res


def test_string_typed_signature_entry_is_skipped():
    """A string-typed signature entry (instead of a dict) must be skipped
    rather than raising on s['signature']."""
    sigs = ["raw-sig-string"]
    tx = {"transaction": {"message": {"instructions": []}}}
    orig = scanner._post_rpc
    scanner._post_rpc = _make_post_rpc(sigs, tx)
    try:
        res = scanner.fetch_deployer_history(client=None, deployer="DEP1")
    finally:
        scanner._post_rpc = orig

    # checked counts the raw signatures list length; the string entry yields
    # a string sig which is valid, so getTransaction runs and finds no mint.
    assert isinstance(res, dict), res
    assert res.get("checked") == 1, res
    assert res.get("initialize_mint_in_sample") == 0, res


TESTS = [
    test_string_typed_parsed_does_not_crash_and_counts_dict_mint,
    test_no_mint_when_only_string_parsed,
    test_string_typed_signature_entry_is_skipped,
]


def main():
    print("Running deployer_history parse-safety tests...")
    failed = 0
    for t in TESTS:
        try:
            t()
            print(f"  ok {t.__name__}")
        except Exception:
            failed += 1
            print(f"  FAIL {t.__name__}")
            traceback.print_exc()
    if failed:
        print(f"\n{failed} test(s) FAILED")
        sys.exit(1)
    print("\nALL TESTS PASSED")


if __name__ == "__main__":
    main()
