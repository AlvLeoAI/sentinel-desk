"""Unit tests for the Mirror Node `Sync` log reader behind the market signal."""

from __future__ import annotations

from datetime import timedelta
from itertools import pairwise

import httpx
import pytest

from sentinel_desk.adapters.hedera.pool_history import (
    SYNC_EVENT_TOPIC0,
    LiveMirrorPoolHistory,
    build_synthetic_history,
    parse_sync_log,
)
from sentinel_desk.domain.errors import InfrastructureUnavailableError
from tests.conftest import FIXED_NOW, POOL_ID

WINDOW = {"since_utc": FIXED_NOW - timedelta(hours=24), "until_utc": FIXED_NOW}


def _log(ts: str, reserve0: int, reserve1: int) -> dict[str, str]:
    return {"timestamp": ts, "data": "0x" + f"{reserve0:064x}" + f"{reserve1:064x}"}


def test_parse_sync_log_decodes_both_reserves() -> None:
    event = parse_sync_log(_log("1796384228.410012000", 7_555_777_507_837, 4_285_010_313_548))
    assert event.reserve0 == 7_555_777_507_837
    assert event.reserve1 == 4_285_010_313_548
    assert event.consensus_seconds == pytest.approx(1796384228.410012)


@pytest.mark.parametrize("data", ["0x", "0x" + "00" * 32, "0x" + "00" * 64])
def test_parse_sync_log_rejects_malformed_or_empty_reserves(data: str) -> None:
    with pytest.raises(ValueError, match="Sync log"):
        parse_sync_log({"timestamp": "1.0", "data": data})


async def test_live_history_follows_pagination_and_orders_oldest_first() -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        if "page=2" not in str(request.url):
            return httpx.Response(
                200,
                json={
                    "logs": [_log("300.0", 3, 30), _log("200.0", 2, 20)],
                    "links": {"next": f"/api/v1/contracts/{POOL_ID}/results/logs?page=2"},
                },
            )
        return httpx.Response(200, json={"logs": [_log("100.0", 1, 10)], "links": {"next": None}})

    source = LiveMirrorPoolHistory("https://mirror.invalid", transport=httpx.MockTransport(handler))
    history = await source.fetch_sync_history(POOL_ID, **WINDOW)

    assert [e.reserve0 for e in history.events] == [1, 2, 3]
    assert history.truncated is False
    first = seen[0]
    assert first.path == f"/api/v1/contracts/{POOL_ID}/results/logs"
    assert first.params["topic0"] == SYNC_EVENT_TOPIC0
    since = int(WINDOW["since_utc"].timestamp())
    assert first.params.get_list("timestamp") == [
        f"gte:{since}.000000000",
        f"lte:{int(FIXED_NOW.timestamp())}.999999999",
    ]

    # A second read inside the cache TTL does not hit the Mirror Node again.
    await source.fetch_sync_history(POOL_ID, **WINDOW)
    assert len(seen) == 2


async def test_live_history_marks_truncation_at_the_page_cap() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"logs": [_log("300.0", 3, 30)], "links": {"next": "/api/v1/more?page=2"}},
        )

    source = LiveMirrorPoolHistory(
        "https://mirror.invalid", max_pages=1, transport=httpx.MockTransport(handler)
    )
    history = await source.fetch_sync_history(POOL_ID, **WINDOW)
    assert history.truncated is True
    assert len(history.events) == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503, json={}),
        httpx.Response(200, json={"logs": [{"timestamp": "1.0", "data": "0xdead"}]}),
    ],
)
async def test_live_history_fails_closed_on_bad_upstream(response: httpx.Response) -> None:
    source = LiveMirrorPoolHistory(
        "https://mirror.invalid", transport=httpx.MockTransport(lambda _r: response)
    )
    with pytest.raises(InfrastructureUnavailableError):
        await source.fetch_sync_history(POOL_ID, **WINDOW)


async def test_live_history_rejects_windows_beyond_the_mirror_limit() -> None:
    source = LiveMirrorPoolHistory(
        "https://mirror.invalid",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"logs": []})),
    )
    with pytest.raises(InfrastructureUnavailableError, match="6-day"):
        await source.fetch_sync_history(
            POOL_ID, since_utc=FIXED_NOW - timedelta(days=8), until_utc=FIXED_NOW
        )


def test_synthetic_history_preserves_the_constant_product_invariant() -> None:
    events = build_synthetic_history(until_utc=FIXED_NOW).events
    assert len(events) == 7
    assert all(a.consensus_seconds < b.consensus_seconds for a, b in pairwise(events))
    assert events[-1].consensus_seconds < FIXED_NOW.timestamp()
    base = events[0].reserve0 * events[0].reserve1
    for event in events[1:]:
        assert abs(event.reserve0 * event.reserve1 - base) / base < 1e-9
