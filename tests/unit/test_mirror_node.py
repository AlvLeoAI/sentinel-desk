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


def _topic_message(seq: int, ts: str, payload: dict[str, object]) -> dict[str, object]:
    import base64
    import json

    return {
        "sequence_number": seq,
        "consensus_timestamp": ts,
        "running_hash": "hash",
        "message": base64.b64encode(json.dumps(payload).encode()).decode(),
    }


async def test_topic_history_since_follows_every_page_and_decodes_payloads() -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        if "page=2" not in str(request.url):
            return httpx.Response(
                200,
                json={
                    "messages": [_topic_message(3, "300.0", {"cycle_id": "c3"})],
                    "links": {"next": "/api/v1/topics/0.0.7000003/messages?page=2"},
                },
            )
        return httpx.Response(
            200,
            json={
                "messages": [
                    _topic_message(2, "200.0", {"cycle_id": "c2"}),
                    _topic_message(1, "100.0", {"cycle_id": "c1"}),
                ],
                "links": {"next": None},
            },
        )

    client = LiveMirrorNodeClient("https://mirror.invalid", transport=httpx.MockTransport(handler))
    messages = await client.fetch_topic_messages_since("0.0.7000003", since_utc=FIXED_NOW)

    assert [m["sequence_number"] for m in messages] == [3, 2, 1]
    assert messages[0]["payload"] == {"cycle_id": "c3"}
    first = seen[0]
    assert first.params["timestamp"] == f"gte:{int(FIXED_NOW.timestamp())}.000000000"
    assert first.params["limit"] == "100"
    assert len(seen) == 2


async def test_topic_history_since_fails_closed_on_a_bad_page() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "page=2" in str(request.url):
            return httpx.Response(503, json={})
        return httpx.Response(
            200,
            json={
                "messages": [_topic_message(3, "300.0", {"cycle_id": "c3"})],
                "links": {"next": "/api/v1/topics/0.0.7000003/messages?page=2"},
            },
        )

    client = LiveMirrorNodeClient("https://mirror.invalid", transport=httpx.MockTransport(handler))
    # A partial history would undercount spend, so one failed page fails the whole read.
    with pytest.raises(InfrastructureUnavailableError, match="HTTP 503"):
        await client.fetch_topic_messages_since("0.0.7000003", since_utc=FIXED_NOW)


async def test_topic_history_since_refuses_a_window_longer_than_the_page_cap() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "messages": [_topic_message(1, "100.0", {"cycle_id": "c1"})],
                "links": {"next": "/api/v1/topics/0.0.7000003/messages?page=next"},
            },
        )

    client = LiveMirrorNodeClient("https://mirror.invalid", transport=httpx.MockTransport(handler))
    with pytest.raises(InfrastructureUnavailableError, match="partial history"):
        await client.fetch_topic_messages_since(
            "0.0.7000003", since_utc=FIXED_NOW, max_pages=2
        )
