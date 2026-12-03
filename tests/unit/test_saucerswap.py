"""Tests for SaucerSwap V1 oracle parsing, Hedera EVM address math, and weibar conversion."""

from __future__ import annotations

import httpx
import pytest

from sentinel_desk.adapters.hedera.saucerswap import (
    LiveSaucerSwapOracle,
    SaucerSwapV1SwapClient,
    entity_id_to_evm_address,
    tinybars_to_weibars,
)
from sentinel_desk.domain.errors import InfrastructureUnavailableError, NetworkGuardError
from tests.conftest import FIXED_NOW, POOL_ID, ROUTER_ID, SAUCE_ID, WHBAR_ID


def test_entity_id_to_evm_address_and_weibar_scaling() -> None:
    assert entity_id_to_evm_address("0.0.19264") == "0x0000000000000000000000000000000000004b40"
    assert tinybars_to_weibars(100_000_000) == 10**18  # 1 HBAR -> 1e18 weibars


def test_swap_client_rejects_mainnet() -> None:
    with pytest.raises(NetworkGuardError):
        SaucerSwapV1SwapClient(
            network="mainnet",
            rpc_url="https://mainnet.hashio.io/api",
            agent_private_key_hex="0x" + "11" * 32,
        )


async def test_live_saucerswap_oracle_parses_pool_reserves() -> None:
    sample_payload = [
        {
            "id": 1,
            "contractId": POOL_ID,
            "tokenA": {"id": WHBAR_ID, "symbol": "HBAR", "decimals": 8},
            "tokenB": {"id": SAUCE_ID, "symbol": "SAUCE", "decimals": 6},
            "tokenReserveA": "7535306521903",
            "tokenReserveB": "4296611444406",
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("User-Agent") == "SentinelDesk/0.1"
        return httpx.Response(200, json=sample_payload)

    oracle = LiveSaucerSwapOracle(transport=httpx.MockTransport(handler))
    snap = await oracle.fetch_pool_snapshot(
        POOL_ID, ROUTER_ID, WHBAR_ID, SAUCE_ID, FIXED_NOW
    )
    assert snap.reserve_in_base_units == 7_535_306_521_903
    assert snap.reserve_out_base_units == 4_296_611_444_406
    assert snap.spot_price_scaled_1e8 > 0


async def test_live_saucerswap_oracle_raises_503_on_http_error() -> None:
    oracle = LiveSaucerSwapOracle(
        transport=httpx.MockTransport(lambda _: httpx.Response(503))
    )
    with pytest.raises(InfrastructureUnavailableError):
        await oracle.fetch_pool_snapshot(POOL_ID, ROUTER_ID, WHBAR_ID, SAUCE_ID, FIXED_NOW)
