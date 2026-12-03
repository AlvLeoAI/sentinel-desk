"""End-to-end ASGI tests for HTTP 402 Blocky402 signal server and buyer client."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from sentinel_desk.adapters.x402.blocky402_client import (
    SECP256K1_HALF_N,
    Blocky402SignalClient,
    sign_ecdsa_low_s,
)
from sentinel_desk.adapters.x402.signal_server import create_x402_signal_router
from sentinel_desk.domain.errors import InfrastructureUnavailableError
from sentinel_desk.domain.models import MarketRegime, PoolSnapshot
from tests.conftest import AGENT_ID, FIXED_NOW, GUARDIAN_ID


def test_sign_ecdsa_low_s_always_normalizes_s_value() -> None:
    from hiero_sdk_python import PrivateKey

    key = PrivateKey.generate_ecdsa()
    for i in range(40):
        sig = sign_ecdsa_low_s(key._private_key, f"payload-{i}".encode())
        assert len(sig) == 64
        s_val = int.from_bytes(sig[32:], "big")
        assert 1 <= s_val <= SECP256K1_HALF_N


async def test_x402_mock_challenge_and_settlement_round_trip(sample_pool: PoolSnapshot) -> None:
    app = FastAPI()
    app.include_router(
        create_x402_signal_router(
            network="mock:local",
            price_tinybars=1_000_000,
            pay_to_account_id=GUARDIAN_ID,
            facilitator_url="https://api.testnet.blocky402.com",
        )
    )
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


async def test_x402_client_rejects_overpriced_402_challenge(sample_pool: PoolSnapshot) -> None:
    app = FastAPI()
    app.include_router(
        create_x402_signal_router(
            network="mock:local",
            price_tinybars=50_000_000,  # 0.5 HBAR > 0.05 HBAR client cap
            pay_to_account_id=GUARDIAN_ID,
            facilitator_url="https://api.testnet.blocky402.com",
        )
    )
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
