"""Hermetic tests for _post_rpc failover + per-scan cache (B10 / F1 / F14).

No network: a fake httpx.Client records the endpoints it was POSTed to and
returns scripted responses (timeouts, 429s, 401s, RPC-error bodies, success)
so we can assert the failover walks every endpoint in order and only raises
once ALL of them are exhausted.

Run with:
    cd backend && python3 -m tests.test_rpc_failover
"""
from __future__ import annotations

import os
import sys
import traceback

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import httpx  # noqa: E402

from services import scanner  # noqa: E402


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status_code=200, json_body=None, text=""):
        self.status_code = status_code
        self._json = json_body if json_body is not None else {}
        self.text = text

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"http {self.status_code}", request=None, response=None)


class FakeClient:
    """Returns scripted outcomes per endpoint. `script` maps endpoint URL ->
    a callable(attempt:int) -> FakeResponse, or raises to simulate a network
    error. Records every (url) POSTed to in `self.calls`."""

    def __init__(self, script):
        self.script = script
        self.calls = []

    def post(self, url, json=None, timeout=None, headers=None):
        self.calls.append(url)
        outcome = self.script[url]
        return outcome(self.calls.count(url) - 1)


# Patch sleeps so the tests run instantly.
scanner.time.sleep = lambda *_a, **_k: None


def _ok_body(result):
    return FakeResponse(200, {"jsonrpc": "2.0", "id": 1, "result": result})


def _rate_limit_http():
    return FakeResponse(429, {}, "rate limited")


def _rpc_error_rate_limit():
    return FakeResponse(200, {"error": {"code": 429, "message": "Too Many Requests"}})


def _rpc_error_blocked():
    return FakeResponse(200, {"error": {"message": "method not available on this plan"}})


def _unauthorized():
    return FakeResponse(401, {}, "unauthorized")


def _timeout(*_a, **_k):
    raise httpx.ReadTimeout("timed out")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_first_endpoint_success_no_fallthrough():
    eps = ["http://a", "http://b", "http://c"]
    scanner.RPC_ENDPOINTS = eps
    client = FakeClient({
        "http://a": lambda _a: _ok_body({"value": 1}),
        "http://b": lambda _a: _ok_body({"value": 2}),
        "http://c": lambda _a: _ok_body({"value": 3}),
    })
    res = scanner._post_rpc(client, "getX", [])
    assert res == {"value": 1}, res
    # Only the first endpoint should be hit.
    assert client.calls == ["http://a"], client.calls


def test_timeout_falls_through_to_next_endpoint():
    eps = ["http://a", "http://b"]
    scanner.RPC_ENDPOINTS = eps
    client = FakeClient({
        "http://a": _timeout,                    # every attempt times out
        "http://b": lambda _a: _ok_body("ok"),
    })
    res = scanner._post_rpc(client, "getX", [])
    assert res == "ok", res
    # a tried MAX_RPC_ATTEMPTS times, then b once.
    assert client.calls.count("http://a") == scanner.MAX_RPC_ATTEMPTS, client.calls
    assert client.calls[-1] == "http://b", client.calls


def test_429_http_falls_through_after_retries():
    eps = ["http://a", "http://b"]
    scanner.RPC_ENDPOINTS = eps
    client = FakeClient({
        "http://a": lambda _a: _rate_limit_http(),
        "http://b": lambda _a: _ok_body("recovered"),
    })
    res = scanner._post_rpc(client, "getX", [])
    assert res == "recovered", res
    assert client.calls.count("http://a") == scanner.MAX_RPC_ATTEMPTS, client.calls


def test_rpc_error_rate_limit_falls_through():
    eps = ["http://a", "http://b"]
    scanner.RPC_ENDPOINTS = eps
    client = FakeClient({
        "http://a": lambda _a: _rpc_error_rate_limit(),
        "http://b": lambda _a: _ok_body("recovered"),
    })
    res = scanner._post_rpc(client, "getX", [])
    assert res == "recovered", res
    assert client.calls.count("http://a") == scanner.MAX_RPC_ATTEMPTS, client.calls


def test_401_breaks_immediately_to_next_endpoint():
    eps = ["http://a", "http://b"]
    scanner.RPC_ENDPOINTS = eps
    client = FakeClient({
        "http://a": lambda _a: _unauthorized(),
        "http://b": lambda _a: _ok_body("recovered"),
    })
    res = scanner._post_rpc(client, "getX", [])
    assert res == "recovered", res
    # 401 should NOT retry — exactly one call to a.
    assert client.calls.count("http://a") == 1, client.calls


def test_blocked_breaks_immediately_to_next_endpoint():
    eps = ["http://a", "http://b"]
    scanner.RPC_ENDPOINTS = eps
    client = FakeClient({
        "http://a": lambda _a: _rpc_error_blocked(),
        "http://b": lambda _a: _ok_body("recovered"),
    })
    res = scanner._post_rpc(client, "getX", [])
    assert res == "recovered", res
    assert client.calls.count("http://a") == 1, client.calls


def test_all_endpoints_exhausted_raises():
    eps = ["http://a", "http://b", "http://c"]
    scanner.RPC_ENDPOINTS = eps
    client = FakeClient({
        "http://a": _timeout,
        "http://b": lambda _a: _rate_limit_http(),
        "http://c": lambda _a: _unauthorized(),
    })
    raised = False
    try:
        scanner._post_rpc(client, "getX", [])
    except RuntimeError as e:
        raised = True
        assert "All RPC endpoints failed" in str(e), str(e)
    assert raised, "expected RuntimeError after all endpoints exhausted"
    # Every endpoint must have been attempted.
    assert "http://a" in client.calls and "http://b" in client.calls and "http://c" in client.calls


def test_per_scan_cache_dedupes_identical_calls():
    eps = ["http://a"]
    scanner.RPC_ENDPOINTS = eps
    client = FakeClient({"http://a": lambda _a: _ok_body({"hit": True})})
    cache = {}
    r1 = scanner._post_rpc(client, "getY", ["p"], cache=cache)
    r2 = scanner._post_rpc(client, "getY", ["p"], cache=cache)
    assert r1 == r2 == {"hit": True}
    # Second identical call must be served from cache — only ONE network POST.
    assert client.calls.count("http://a") == 1, client.calls


def test_cache_distinguishes_different_params():
    eps = ["http://a"]
    scanner.RPC_ENDPOINTS = eps
    client = FakeClient({"http://a": lambda i: _ok_body({"n": i})})
    cache = {}
    r1 = scanner._post_rpc(client, "getY", ["p1"], cache=cache)
    r2 = scanner._post_rpc(client, "getY", ["p2"], cache=cache)
    assert r1 != r2, (r1, r2)
    assert client.calls.count("http://a") == 2, client.calls


TESTS = [
    test_first_endpoint_success_no_fallthrough,
    test_timeout_falls_through_to_next_endpoint,
    test_429_http_falls_through_after_retries,
    test_rpc_error_rate_limit_falls_through,
    test_401_breaks_immediately_to_next_endpoint,
    test_blocked_breaks_immediately_to_next_endpoint,
    test_all_endpoints_exhausted_raises,
    test_per_scan_cache_dedupes_identical_calls,
    test_cache_distinguishes_different_params,
]


def main():
    print("Running RPC failover + cache tests...")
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
