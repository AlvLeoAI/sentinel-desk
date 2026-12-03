"""Offline-by-default test harness and synthetic Hedera Testnet fixtures."""

from __future__ import annotations

import os
import socket
from datetime import UTC, datetime, timedelta

import pytest

from sentinel_desk.domain.models import (
    AllowedPair,
    MarketRegime,
    MirrorAccountSnapshot,
    PoolSnapshot,
    TradeAction,
    TradeMandate,
    TradeProposal,
    X402SignalReceipt,
)

FIXED_NOW = datetime(2026, 12, 3, 18, 0, 0, tzinfo=UTC)
WHBAR_ID = "0.0.15058"
SAUCE_ID = "0.0.1183558"
ROUTER_ID = "0.0.19264"
POOL_ID = "0.0.2656382"
AGENT_ID = "0.0.7000001"
GUARDIAN_ID = "0.0.7000002"


@pytest.fixture(autouse=True)
def block_outbound_network(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Fail immediately if unit/integration tests attempt real external network I/O."""
    if request.node.get_closest_marker("live_testnet") and os.getenv("SENTINEL_LIVE_TESTS") == "1":
        return

    real_create_connection = socket.create_connection

    def guarded_create_connection(address: tuple[str, int], *args: object, **kwargs: object):
        host = address[0]
        if host in ("127.0.0.1", "localhost", "::1"):
            return real_create_connection(address, *args, **kwargs)  # type: ignore[arg-type]
        raise RuntimeError(f"Outbound network access blocked in offline tests: {address!r}")

    monkeypatch.setattr(socket, "create_connection", guarded_create_connection)


@pytest.fixture
def sample_pair() -> AllowedPair:
    return AllowedPair(
        token_in=WHBAR_ID,
        token_out=SAUCE_ID,
        router_id=ROUTER_ID,
        pool_id=POOL_ID,
        token_in_symbol="WHBAR",
        token_out_symbol="SAUCE",
        token_in_decimals=8,
        token_out_decimals=6,
    )


@pytest.fixture
def sample_mandate(sample_pair: AllowedPair) -> TradeMandate:
    return TradeMandate(
        mandate_id="mandate-testnet-v1",
        agent_account_id=AGENT_ID,
        guardian_account_id=GUARDIAN_ID,
        allowed_pairs=(sample_pair,),
        auto_approve_limit_base_units=500_000_000,  # 5 HBAR
        hard_per_trade_limit_base_units=2_500_000_000,  # 25 HBAR
        rolling_window_limit_base_units=5_000_000_000,  # 50 HBAR / 24h
        rolling_window_seconds=86_400,
        max_slippage_bps=150,  # 1.50%
        max_price_impact_bps=200,  # 2.00%
        valid_from=FIXED_NOW - timedelta(hours=1),
        valid_until=FIXED_NOW + timedelta(days=7),
    )


@pytest.fixture
def sample_mirror() -> MirrorAccountSnapshot:
    return MirrorAccountSnapshot(
        account_id=AGENT_ID,
        hbar_tinybars=10_000_000_000,  # 100 HBAR
        token_balances={SAUCE_ID: 10_000_000},
        associated_tokens=frozenset({WHBAR_ID, SAUCE_ID}),
        consensus_timestamp=FIXED_NOW - timedelta(seconds=3),
        fetched_at=FIXED_NOW,
    )


@pytest.fixture
def sample_pool() -> PoolSnapshot:
    return PoolSnapshot(
        pool_id=POOL_ID,
        router_id=ROUTER_ID,
        token_in=WHBAR_ID,
        token_out=SAUCE_ID,
        token_in_symbol="WHBAR",
        token_out_symbol="SAUCE",
        reserve_in_base_units=7_535_306_521_903,  # ~75,353 HBAR
        reserve_out_base_units=4_296_611_444_406,  # ~4.29M SAUCE
        spot_price_scaled_1e8=57_019_730,
        observed_at=FIXED_NOW,
    )


@pytest.fixture
def sample_signal() -> X402SignalReceipt:
    return X402SignalReceipt(
        signal_id="sig-20261203-001",
        provider_url="http://127.0.0.1:8000/x402/signal",
        regime=MarketRegime.NORMAL,
        volatility_bps=45,
        recommended_bias="ACCUMULATE",
        summary="Normal WHBAR/SAUCE depth and 45 bps realized volatility.",
        payment_network="mock:local",
        payment_amount_tinybars=1_000_000,  # 0.01 HBAR
        payment_tx_id="0.0.7000001@1796321000.000000000",
        facilitator_url="https://api.testnet.blocky402.com",
        received_at=FIXED_NOW,
    )


@pytest.fixture
def sample_proposal() -> TradeProposal:
    return TradeProposal(
        action=TradeAction.SWAP,
        token_in=WHBAR_ID,
        token_out=SAUCE_ID,
        router_id=ROUTER_ID,
        amount_in_base_units=200_000_000,  # 2 HBAR (within 5 HBAR auto cap)
        max_slippage_bps=100,  # 1.00%
        thesis="Smart-DCA accumulation under NORMAL regime with deep pool reserves.",
        cited_signal_id="sig-20261203-001",
    )
