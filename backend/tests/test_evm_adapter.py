"""Hermetic tests for the Robinhood Chain EVM adapter.

No network: the JSON-RPC transport (``core.rpc.EthRpc._post``) and the
Blockscout REST layer (``core.rpc.Blockscout._get``) are monkeypatched with
scripted responses, mirroring the existing "monkeypatch the HTTP layer" test
pattern used for the Solana scanner.

Covers the five required cases:
  * official RWA token (upgradeable/owner penalties relaxed),
  * impersonation scam (heavy risk-modifier penalty),
  * normal memecoin,
  * honeypot (sell-path transfer reverts),
  * clean token (high score).

Plus ABI-codec unit tests and a `@pytest.mark.live` smoke test that only runs
when an RPC key is present.

Run with:
    cd backend && python3 -m pytest tests/test_evm_adapter.py -q
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from adapters import get_adapter  # noqa: E402
from adapters.evm import CONFIG, InvalidAddressError  # noqa: E402
from core import cache as cache_mod  # noqa: E402
from core import rpc as ethrpc  # noqa: E402


@pytest.fixture(autouse=True)
def _restore_real_honeypot_payload():
    """Undo the global ``honeypot_check_payload`` monkeypatch that
    ``tests/test_score_integration.py`` installs at import time.

    That module permanently rebinds ``services.honeypot.honeypot_check_payload``
    to a fake that only inspects a ``status`` key. Our EVM report emits a
    ``verdict`` key instead, so under full-suite ordering the fake would score a
    honeypot as "pass". We swap in the real verdict->status mapping for the
    duration of each EVM test, then restore whatever was there so we don't break
    the integration tests that depend on the fake.
    """
    import importlib

    from services import honeypot as _hp
    saved = _hp.honeypot_check_payload
    importlib.reload(_hp)  # restores the real implementation on the module
    try:
        yield
    finally:
        _hp.honeypot_check_payload = saved

RH = CONFIG["robinhood"]
V2_FACTORY = RH["uniswap_v2_factory"].lower()
V3_FACTORY = RH["uniswap_v3_factory"].lower()
ROUTER = RH["uniswap_v2_router"].lower()

WETH = "0x1111111111111111111111111111111111111111"
PAIR = "0x2222222222222222222222222222222222222222"
DEPLOYER = "0x3333333333333333333333333333333333333333"
HOLDER = "0x4444444444444444444444444444444444444444"
OWNER = "0x9999999999999999999999999999999999999999"

TSLA_OFFICIAL = RH["official_tokens"]["TSLA"]
FAKE_TSLA = "0xdeadbeef00000000000000000000000000000001"
MEME = "0xdeadbeef00000000000000000000000000000002"
HONEY = "0xdeadbeef00000000000000000000000000000003"
CLEAN = "0xdeadbeef00000000000000000000000000000004"

REVERT = object()


def _hex_uint(v: int) -> str:
    return "0x" + ethrpc.enc_uint(v)


def _hex_addr(a: str) -> str:
    return "0x" + ethrpc.enc_address(a)


def _hex_string(s: str) -> str:
    raw = s.encode().hex()
    return "0x" + ethrpc.enc_uint(0x20) + ethrpc.enc_uint(len(s)) + raw.ljust(
        ((len(raw) + 63) // 64) * 64, "0")


def _amounts_out(data: str) -> str:
    # Flat 1:1 quote so the round-trip loss is ~0 (non-honeypot tax path).
    amount_in = int(ethrpc._strip0x(data)[8:8 + 64] or "0", 16)
    return "0x" + ethrpc.enc_uint(0x20) + ethrpc.enc_uint(2) + ethrpc.enc_uint(
        amount_in) + ethrpc.enc_uint(amount_in)


class Scenario:
    """Describes one token's on-chain + explorer state."""

    def __init__(self, token, symbol, name="Token", owner=OWNER,
                 renounced=False, upgradeable=False, mintable=False,
                 sell_reverts=False, weth_reserve=20 * 10**18,
                 holders=None, prior_deployments=1, swap_logs=20,
                 lp_burned_pct=100, has_pair=True):
        self.token = token.lower()
        self.symbol = symbol
        self.name = name
        self.owner = ethrpc.ZERO_ADDRESS if renounced else owner
        self.upgradeable = upgradeable
        self.mintable = mintable
        self.sell_reverts = sell_reverts
        self.weth_reserve = weth_reserve
        self.holders = holders if holders is not None else [
            (HOLDER, 5 * 10**18), (DEPLOYER, 3 * 10**18),
            ("0x5555555555555555555555555555555555555555", 2 * 10**18),
        ]
        self.prior_deployments = prior_deployments
        self.swap_logs = swap_logs
        self.lp_burned_pct = lp_burned_pct
        self.has_pair = has_pair

    # -- eth_call dispatch --------------------------------------------------
    def eth_call(self, to, sel, data):
        to = to.lower()
        if to == ROUTER:
            if sel == ethrpc.SEL_WETH:
                return _hex_addr(WETH)
            if sel == ethrpc.SEL_GET_AMOUNTS_OUT:
                return _amounts_out(data)
            if sel == ethrpc.SEL_SWAP_EXACT_ETH:
                return _hex_uint(1)  # buy sim succeeds
        if to == V2_FACTORY and sel == ethrpc.SEL_GET_PAIR:
            return _hex_addr(PAIR if self.has_pair else ethrpc.ZERO_ADDRESS)
        if to == V3_FACTORY and sel == ethrpc.SEL_GET_POOL:
            return _hex_addr(ethrpc.ZERO_ADDRESS)
        if to == PAIR:
            if sel == ethrpc.SEL_GET_RESERVES:
                return "0x" + ethrpc.enc_uint(self.weth_reserve) + \
                    ethrpc.enc_uint(10**24) + ethrpc.enc_uint(0)
            if sel == ethrpc.SEL_TOKEN0:
                return _hex_addr(WETH)
            if sel == ethrpc.SEL_TOTAL_SUPPLY:
                return _hex_uint(1000 * 10**18)
            if sel == ethrpc.SEL_BALANCE_OF:
                target = ethrpc.dec_address(data[10:])
                if target.lower() == ethrpc.DEAD_ADDRESS.lower():
                    return _hex_uint(int(1000 * 10**18 * self.lp_burned_pct / 100))
                return _hex_uint(0)
        if to == self.token:
            if sel == ethrpc.SEL_NAME:
                return _hex_string(self.name)
            if sel == ethrpc.SEL_SYMBOL:
                return _hex_string(self.symbol)
            if sel == ethrpc.SEL_DECIMALS:
                return _hex_uint(18)
            if sel == ethrpc.SEL_TOTAL_SUPPLY:
                return _hex_uint(10**24)
            if sel == ethrpc.SEL_OWNER:
                return _hex_addr(self.owner)
            if sel == ethrpc.SEL_GET_OWNER:
                return _hex_addr(self.owner)
            if sel == ethrpc.SEL_TRANSFER:
                return REVERT if self.sell_reverts else _hex_uint(1)
        return "0x"

    def storage(self, addr, slot):
        if addr.lower() == self.token and slot == ethrpc.EIP1967_ADMIN_SLOT \
                and self.upgradeable:
            return _hex_addr(OWNER)
        return _hex_uint(0)

    def code(self, addr):
        if addr.lower() == self.token:
            base = "0x6080604052"
            return base + ("40c10f19" if self.mintable else "aabbccdd")
        return "0x"

    def logs(self):
        out = []
        for i in range(self.swap_logs):
            recipient = "0x" + f"{i:040x}"
            out.append({
                "blockNumber": hex(500000 + i),
                "topics": [ethrpc.TOPIC_V2_SWAP, _hex_addr(recipient),
                           _hex_addr(recipient)],
                "data": "0x",
            })
        return out


def _install(monkeypatch, scenario: Scenario, tmp_path):
    # Isolate the SQLite cache per-test so cached scans don't bleed across.
    monkeypatch.setattr(cache_mod, "_DB_PATH", str(tmp_path / "cache.sqlite"))
    monkeypatch.setenv("EVM_ETH_PRICE_USD", "3000")

    def fake_post(self, payload):
        method = payload["method"]
        params = payload.get("params") or []
        if method == "eth_call":
            tx = params[0]
            to = tx.get("to", "")
            data = tx.get("data", "")
            sel = data[:10]
            res = scenario.eth_call(to, sel, data)
            if res is REVERT:
                return {"error": {"code": 3, "message": "execution reverted"}}
            return {"result": res}
        if method == "eth_getStorageAt":
            return {"result": scenario.storage(params[0], params[1])}
        if method == "eth_getCode":
            return {"result": scenario.code(params[0])}
        if method == "eth_blockNumber":
            return {"result": hex(505000)}
        if method == "eth_getLogs":
            flt = params[0] if params else {}
            lo = int(flt.get("fromBlock", "0x0"), 16)
            hi = int(flt.get("toBlock", "0x0"), 16)
            in_range = [lg for lg in scenario.logs()
                        if lo <= int(lg["blockNumber"], 16) <= hi]
            return {"result": in_range}
        return {"result": None}

    def fake_get(self, path, params=None):
        params = params or {}
        if path.endswith("/holders"):
            return {"items": [
                {"address": {"hash": a}, "value": str(v)}
                for a, v in scenario.holders]}
        if path.startswith("/api/v2/tokens/"):
            return {"holders": str(len(scenario.holders))}
        if path.startswith("/api/v2/smart-contracts/"):
            return {"creator_address_hash": DEPLOYER,
                    "creation_tx_hash": "0xtx"}
        if path == "/api" and params.get("action") == "txlist":
            rows = []
            for i in range(scenario.prior_deployments):
                created = scenario.token if i == 0 else f"0x{i:040x}"
                rows.append({"to": "", "contractAddress": created,
                             "blockNumber": str(499000 + i)})
            return {"result": rows}
        return None

    monkeypatch.setattr(ethrpc.EthRpc, "_post", fake_post)
    monkeypatch.setattr(ethrpc.Blockscout, "_get", fake_get)
    # Skip the httpx DexScreener call; force on-chain reserve valuation.
    from adapters.evm import _BaseEVMAdapter
    monkeypatch.setattr(_BaseEVMAdapter, "_dexscreener_liquidity",
                        lambda self, token: 0.0)


# ===========================================================================
# ABI codec unit tests
# ===========================================================================
def test_codec_roundtrips():
    a = "0x322F0929c4625eD5bAd873c95208D54E1c003b2d"
    assert ethrpc.dec_address(ethrpc.enc_address(a)) == a.lower()
    assert ethrpc.dec_uint(_hex_uint(123456)) == 123456
    assert ethrpc.dec_string(_hex_string("TSLA")) == "TSLA"
    # legacy bytes32 symbol
    b32 = "0x" + "5453".ljust(0, "0")  # noqa
    assert ethrpc.dec_string("0x" + "54534c41".ljust(64, "0")) == "TSLA"
    assert ethrpc.dec_uint_array(
        "0x" + ethrpc.enc_uint(0x20) + ethrpc.enc_uint(2)
        + ethrpc.enc_uint(7) + ethrpc.enc_uint(9)) == [7, 9]


# ===========================================================================
# Adapter behavior tests
# ===========================================================================
def test_official_rwa_relaxes_ownership(monkeypatch, tmp_path):
    sc = Scenario(TSLA_OFFICIAL, "TSLA", name="Tesla",
                  renounced=False, upgradeable=True, mintable=True)
    _install(monkeypatch, sc, tmp_path)
    a = get_adapter("robinhood")
    rep = a.scan(TSLA_OFFICIAL)
    assert rep["evm_signals"]["is_official_rwa"] is True
    assert rep["evm_signals"]["rwa_impersonation"] is False
    # Even though it's an upgradeable proxy with a live owner + mint(), the
    # official allowlist relaxes those penalties -> both checks pass.
    assert rep["mint_info"]["mint_authority"] is None
    assert rep["mint_info"]["freeze_authority"] is None
    checks = {c["id"]: c["status"] for c in rep["risk"]["checks"]}
    assert checks["mint_authority"] == "pass"
    assert checks["freeze_authority"] == "pass"
    assert "rwa_impersonation" not in rep["risk_modifiers"]


def test_impersonation_scam_heavy_penalty(monkeypatch, tmp_path):
    sc = Scenario(FAKE_TSLA, "TSLA", name="Tesla Inc",
                  renounced=False, upgradeable=True, mintable=True)
    _install(monkeypatch, sc, tmp_path)
    a = get_adapter("robinhood")
    rep = a.scan(FAKE_TSLA)
    assert rep["evm_signals"]["is_official_rwa"] is False
    assert rep["evm_signals"]["rwa_impersonation"] is True
    assert "rwa_impersonation" in rep["risk_modifiers"]
    assert rep["risk_modifiers"]["rwa_impersonation"]["penalty"] == 45
    assert rep["risk"]["modifier_penalty"] >= 45
    # Non-official upgradeable + owner-mintable => penalties NOT relaxed.
    assert rep["mint_info"]["mint_authority"] is not None
    assert rep["mint_info"]["freeze_authority"] is not None
    # Score is meaningfully docked vs. base.
    assert rep["risk"]["score"] < rep["risk"]["base_score"]


def test_normal_memecoin(monkeypatch, tmp_path):
    sc = Scenario(MEME, "PEPE", name="Pepe", renounced=True,
                  upgradeable=False, mintable=False, prior_deployments=1)
    _install(monkeypatch, sc, tmp_path)
    a = get_adapter("robinhood")
    rep = a.scan(MEME)
    assert rep["evm_signals"]["is_official_rwa"] is False
    assert rep["evm_signals"]["rwa_impersonation"] is False
    assert "rwa_impersonation" not in rep["risk_modifiers"]
    checks = {c["id"]: c["status"] for c in rep["risk"]["checks"]}
    # Renounced + non-upgradeable + non-mintable => ownership checks pass.
    assert checks["mint_authority"] == "pass"
    assert checks["freeze_authority"] == "pass"
    assert rep["risk"]["score"] >= 60


def test_honeypot_sell_blocked(monkeypatch, tmp_path):
    sc = Scenario(HONEY, "SCAM", name="Scam", renounced=True,
                  sell_reverts=True)
    _install(monkeypatch, sc, tmp_path)
    a = get_adapter("robinhood")
    rep = a.scan(HONEY)
    hp = rep["honeypot"]
    assert hp["sell_ok"] is False
    assert hp["verdict"] == "honeypot"
    checks = {c["id"]: c["status"] for c in rep["risk"]["checks"]}
    assert checks["honeypot"] == "fail"


def test_clean_token_high_score(monkeypatch, tmp_path):
    sc = Scenario(CLEAN, "CLEAN", name="Clean", renounced=True,
                  upgradeable=False, mintable=False, lp_burned_pct=100,
                  prior_deployments=1, swap_logs=20)
    _install(monkeypatch, sc, tmp_path)
    a = get_adapter("robinhood")
    rep = a.scan(CLEAN)
    assert rep["honeypot"]["verdict"] == "safe"
    checks = {c["id"]: c["status"] for c in rep["risk"]["checks"]}
    assert checks["mint_authority"] == "pass"
    assert checks["freeze_authority"] == "pass"
    assert checks["liquidity"] == "pass"
    assert checks["lp_burn"] == "pass"
    assert checks["honeypot"] == "pass"
    assert rep["risk"]["score"] >= 90


def test_scan_uses_cache(monkeypatch, tmp_path):
    sc = Scenario(CLEAN, "CLEAN", renounced=True)
    _install(monkeypatch, sc, tmp_path)
    a = get_adapter("robinhood")
    first = a.scan(CLEAN)
    assert "cached" not in first
    second = a.scan(CLEAN)
    assert second.get("cached") is True


def test_invalid_address():
    a = get_adapter("robinhood")
    for bad in ["", "0x123", "not-an-addr", "0x" + "z" * 40]:
        with pytest.raises(InvalidAddressError):
            a.scan(bad)


def test_granular_token_meta(monkeypatch, tmp_path):
    sc = Scenario(CLEAN, "CLEAN", name="Clean Coin", renounced=True)
    _install(monkeypatch, sc, tmp_path)
    a = get_adapter("robinhood")
    meta = a.token_meta(CLEAN)
    assert meta["symbol"] == "CLEAN"
    assert meta["name"] == "Clean Coin"
    assert meta["decimals"] == 18


def test_stub_evm_chains_not_implemented():
    for chain in ("eth", "base", "bsc"):
        assert get_adapter(chain).IMPLEMENTED is False


@pytest.mark.live
def test_live_tsla_scan():
    if not os.environ.get("ALCHEMY_API_KEY"):
        pytest.skip("no ALCHEMY_API_KEY set — skipping live Robinhood scan")
    a = get_adapter("robinhood")
    rep = a.scan(TSLA_OFFICIAL)
    assert rep["chain"] == "robinhood"
    assert 0 <= rep["risk"]["score"] <= 100
    assert rep["evm_signals"]["is_official_rwa"] is True
