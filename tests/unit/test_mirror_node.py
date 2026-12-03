"""Tests for Hedera Mirror Node adapter including staleness guard and 5xx errors."""

from __future__ import annotations

import httpx
import pytest

from sentinel_desk.adapters.hedera.mirror_node import LiveMirrorNodeClient
from sentinel_desk.domain.errors import InfrastructureUnavailableError, MirrorNodeStaleError
from tests.conftest import AGENT_ID, FIXED_NOW, SAUCE_ID, WHBAR_ID


async def test_mirror_node_parses_live_shape_and_associations() -> None:
    fresh_ts = f"{int(FIXED_NOW.timestamp()) - 3}.000000000"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/blocks":
            return httpx.Response(200, json={"blocks": [{"timestamp": {"to": fresh_ts}}]})
        if request.url.path == f"/api/v1/accounts/{AGENT_ID}":
            return httpx.Response(200, json={"balance": {"balance": 4_200_000_000}})
        if request.url.path == f"/api/v1/accounts/{AGENT_ID}/tokens":
            return httpx.Response(
                200,
                json={"tokens": [{"token_id": SAUCE_ID, "balance": 12_500_000}]},
            )
        return httpx.Response(404)

    client = LiveMirrorNodeClient(
        "https://testnet.mirrornode.hedera.com",
        max_lag_seconds=30,
        transport=httpx.MockTransport(handler),
    )
    snap = await client.fetch_account_snapshot(
        AGENT_ID,
        expected_tokens=(WHBAR_ID, SAUCE_ID),
        now_utc=FIXED_NOW,
    )
    assert snap.hbar_tinybars == 4_200_000_000
    assert snap.token_balances[SAUCE_ID] == 12_500_000
    assert SAUCE_ID in snap.associated_tokens


async def test_mirror_node_stale_head_raises_503() -> None:
    stale_ts = f"{int(FIXED_NOW.timestamp()) - 90}.000000000"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"blocks": [{"timestamp": {"to": stale_ts}}]})

    client = LiveMirrorNodeClient(
        "https://testnet.mirrornode.hedera.com",
        max_lag_seconds=30,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(MirrorNodeStaleError):
        await client.fetch_account_snapshot(
            AGENT_ID,
            expected_tokens=(SAUCE_ID,),
            now_utc=FIXED_NOW,
        )


async def test_mirror_node_http_500_raises_infrastructure_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="upstream failure")

    client = LiveMirrorNodeClient(
        "https://testnet.mirrornode.hedera.com",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(InfrastructureUnavailableError):
        await client.fetch_account_snapshot(
            AGENT_ID,
            expected_tokens=(SAUCE_ID,),
            now_utc=FIXED_NOW,
        )
