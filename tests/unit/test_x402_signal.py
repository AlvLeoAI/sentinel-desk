"""End-to-end ASGI tests for HTTP 402 Blocky402 signal server and buyer client."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from sentinel_desk.adapters.hedera.pool_history import (
    FakePoolHistory,
    PoolSyncEvent,
    PoolSyncHistory,
    build_synthetic_history,
)
from sentinel_desk.adapters.x402.blocky402_client import (
    SECP256K1_HALF_N,
    Blocky402SignalClient,
    sign_ecdsa_low_s,
)
from sentinel_desk.adapters.x402.signal_server import (
    MarketSignalEngine,
    SignalRequestDTO,
    compute_market_signal,
    compute_path_stats,
    create_x402_signal_router,
)
from sentinel_desk.domain.errors import InfrastructureUnavailableError
from sentinel_desk.domain.models import MarketRegime, PoolSnapshot
from tests.conftest import AGENT_ID, FIXED_NOW, GUARDIAN_ID, POOL_ID, SAUCE_ID, WHBAR_ID


def _signal_router_app(
    *,
    price_tinybars: int = 1_000_000,
    history: FakePoolHistory | None = None,
) -> FastAPI:
    app = FastAPI()
    app.include_router(
        create_x402_signal_router(
            network="mock:local",
            price_tinybars=price_tinybars,
            pay_to_account_id=GUARDIAN_ID,
            facilitator_url="https://api.testnet.blocky402.com",
            engine=MarketSignalEngine(history or FakePoolHistory()),
            now_provider=lambda: FIXED_NOW,
        )
    )
    return app


def _request(reserve_in: int = 7_535_306_521_903) -> SignalRequestDTO:
    return SignalRequestDTO(
        cycle_id="cyc-stats",
        pool_id=POOL_ID,
        token_in=WHBAR_ID,
        token_out=SAUCE_ID,
        reserve_in_base_units=reserve_in,
        reserve_out_base_units=4_296_611_444_406,
    )


def _history(*reserves: tuple[int, int]) -> PoolSyncHistory:
    return PoolSyncHistory(
        events=tuple(
            PoolSyncEvent(consensus_seconds=1_000.0 + i, reserve0=r0, reserve1=r1)
            for i, (r0, r1) in enumerate(reserves)
        )
    )


def test_path_stats_measure_volatility_range_and_drift_from_reserves() -> None:
    # token_out per token_in: 2.00 -> 2.02 (+1%) -> 2.00 (-1%), so two ~100 bps moves.
    history = _history((1_000_000, 2_000_000), (1_000_000, 2_020_000), (1_000_000, 2_000_000))
    stats = compute_path_stats(history, token_in_is_token0=True)
    assert stats.sample_count == 3
    assert stats.realized_vol_bps == 141  # sqrt(2) x ~99.5 bps log return
    assert stats.max_move_bps == 100
    assert stats.price_range_bps == 100
    assert stats.net_drift_bps == 0


def test_path_stats_orientation_flips_drift_sign_only() -> None:
    history = _history((1_000_000, 2_000_000), (1_000_000, 2_100_000))
    as_token0 = compute_path_stats(history, token_in_is_token0=True)
    as_token1 = compute_path_stats(history, token_in_is_token0=False)
    assert as_token0.net_drift_bps == 500
    assert as_token1.net_drift_bps == -476
    assert as_token0.realized_vol_bps == as_token1.realized_vol_bps


def test_path_stats_with_no_price_path_report_zero_volatility() -> None:
    assert compute_path_stats(_history(), token_in_is_token0=True).realized_vol_bps == 0
    single = compute_path_stats(_history((5, 7)), token_in_is_token0=True)
    assert (single.sample_count, single.realized_vol_bps) == (1, 0)


@pytest.mark.parametrize(
    ("reserves", "reserve_in", "expected"),
    [
        (((1_000_000, 2_000_000), (1_000_000, 2_002_000)), 7_535_306_521_903, "LOW_VOL"),
        (((1_000_000, 2_000_000), (1_000_000, 2_020_000)), 7_535_306_521_903, "NORMAL"),
        (((1_000_000, 2_000_000), (1_000_000, 2_080_000)), 7_535_306_521_903, "HIGH_VOL"),
        # Depth below the 1,000 HBAR floor wins over a calm price path.
        (((1_000_000, 2_000_000), (1_000_000, 2_002_000)), 50_000_000_000, "THIN_LIQUIDITY"),
    ],
)
def test_regime_is_classified_from_measured_history(
    reserves: tuple[tuple[int, int], ...],
    reserve_in: int,
    expected: str,
) -> None:
    signal = compute_market_signal(
        _request(reserve_in),
        _history(*reserves),
        window_seconds=86_400,
        now_utc=FIXED_NOW,
    )
    assert signal["regime"] == expected
    assert signal["sample_count"] == 2
    assert signal["window_seconds"] == 86_400


def test_truncated_history_reports_only_the_window_it_covers() -> None:
    events = build_synthetic_history(until_utc=FIXED_NOW).events
    signal = compute_market_signal(
        _request(),
        PoolSyncHistory(events=events, truncated=True),
        window_seconds=86_400,
        now_utc=FIXED_NOW,
    )
    assert signal["window_seconds"] == 21_000  # 7 synthetic updates spaced 3,000s apart


@pytest.mark.hedera_extra
def test_sign_ecdsa_low_s_always_normalizes_s_value() -> None:
    from hiero_sdk_python import PrivateKey

    key = PrivateKey.generate_ecdsa()
    for i in range(40):
        sig = sign_ecdsa_low_s(key._private_key, f"payload-{i}".encode())
        assert len(sig) == 64
        s_val = int.from_bytes(sig[32:], "big")
        assert 1 <= s_val <= SECP256K1_HALF_N


async def test_x402_mock_challenge_and_settlement_round_trip(sample_pool: PoolSnapshot) -> None:
    app = _signal_router_app()
    client = Blocky402SignalClient(
        signal_url="http://testserver/x402/signal",
        facilitator_url="https://api.testnet.blocky402.com",
        network="mock",
        agent_account_id=AGENT_ID,
        agent_private_key="",
        max_price_tinybars=5_000_000,
        transport=httpx.ASGITransport(app=app),
    )
    receipt = await client.purchase_market_signal(
        pool=sample_pool,
        cycle_id="cyc-x402-1",
        now_utc=FIXED_NOW,
    )
    assert receipt.regime == MarketRegime.NORMAL
    assert receipt.payment_amount_tinybars == 1_000_000
    assert receipt.payment_tx_id.startswith("mock-x402-")
    assert receipt.sample_count == 7
    assert receipt.window_seconds == 86_400
    assert receipt.volatility_bps > 0


async def test_x402_server_returns_503_when_history_is_unavailable(
    sample_pool: PoolSnapshot,
) -> None:
    app = _signal_router_app(
        history=FakePoolHistory(
            fail_with=InfrastructureUnavailableError("logs down", dependency="mirror_node")
        )
    )
    client = Blocky402SignalClient(
        signal_url="http://testserver/x402/signal",
        facilitator_url="https://api.testnet.blocky402.com",
        network="mock",
        agent_account_id=AGENT_ID,
        agent_private_key="",
        transport=httpx.ASGITransport(app=app),
    )
    with pytest.raises(InfrastructureUnavailableError, match="HTTP 503"):
        await client.purchase_market_signal(
            pool=sample_pool,
            cycle_id="cyc-x402-nohistory",
            now_utc=FIXED_NOW,
        )


async def test_x402_client_rejects_overpriced_402_challenge(sample_pool: PoolSnapshot) -> None:
    app = _signal_router_app(price_tinybars=50_000_000)  # 0.5 HBAR > 0.05 HBAR client cap
    client = Blocky402SignalClient(
        signal_url="http://testserver/x402/signal",
        facilitator_url="https://api.testnet.blocky402.com",
        network="mock",
        agent_account_id=AGENT_ID,
        agent_private_key="",
        max_price_tinybars=5_000_000,
        transport=httpx.ASGITransport(app=app),
    )
    with pytest.raises(InfrastructureUnavailableError, match="exceeds client cap"):
        await client.purchase_market_signal(
            pool=sample_pool,
            cycle_id="cyc-x402-overpriced",
            now_utc=FIXED_NOW,
        )
