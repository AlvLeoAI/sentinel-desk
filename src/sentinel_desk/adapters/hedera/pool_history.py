"""SaucerSwap V1 pool reserve history read from Hedera Mirror Node `Sync` event logs.

A constant-product pool's spot price changes only when its reserves change, and every
reserve change emits `Sync(uint112 reserve0, uint112 reserve1)`. Reading those logs therefore
gives the pool's complete price path over a window rather than a sampled approximation.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

import httpx

from sentinel_desk.domain.errors import InfrastructureUnavailableError
from sentinel_desk.domain.models import HederaEntityId

# keccak256("Sync(uint112,uint112)") — Uniswap V2 pair event emitted by SaucerSwap V1 pools.
SYNC_EVENT_TOPIC0 = "0x1c411e9a96e071241c2f21f7726b17ae89e3cab4c78be50e062b03a9fffbbad1"
# Mirror Node rejects log timestamp ranges of 7 days or more, so stay a day inside that.
MIRROR_MAX_LOOKBACK_SECONDS = 518_400
MIRROR_LOGS_PAGE_LIMIT = 100


@dataclass(frozen=True, slots=True)
class PoolSyncEvent:
    """One reserve update of a V2 pair, in the pair's own token0/token1 order."""

    consensus_seconds: float
    reserve0: int
    reserve1: int


@dataclass(frozen=True, slots=True)
class PoolSyncHistory:
    """Reserve updates ordered oldest to newest.

    `truncated` is True when the page cap was reached before the start of the requested
    window, in which case `events` cover only the most recent part of it.
    """

    events: tuple[PoolSyncEvent, ...]
    truncated: bool = False


class PoolHistoryPort(Protocol):
    async def fetch_sync_history(
        self,
        pool_id: HederaEntityId,
        *,
        since_utc: datetime,
        until_utc: datetime,
    ) -> PoolSyncHistory: ...


def parse_sync_log(log: dict[str, Any]) -> PoolSyncEvent:
    """Decode a Mirror Node contract log entry carrying a `Sync` event."""
    data = str(log.get("data") or "")
    payload = data[2:] if data.startswith("0x") else data
    if len(payload) != 128:
        raise ValueError(f"Sync log data must be 2 x 32 bytes, got {len(payload) // 2} bytes")
    reserve0 = int(payload[:64], 16)
    reserve1 = int(payload[64:], 16)
    if reserve0 <= 0 or reserve1 <= 0:
        raise ValueError("Sync log reported an empty reserve")
    return PoolSyncEvent(
        consensus_seconds=float(log["timestamp"]),
        reserve0=reserve0,
        reserve1=reserve1,
    )


class LiveMirrorPoolHistory:
    """Reads a pool's `Sync` logs from the Hedera Mirror Node REST API."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 6.0,
        max_pages: int = 10,
        cache_ttl_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_pages = max_pages
        self.cache_ttl_seconds = cache_ttl_seconds
        self._transport = transport
        # Keyed by (pool, window length) so repeated cycles do not re-read the same logs.
        self._cache: dict[tuple[str, int], tuple[float, PoolSyncHistory]] = {}

    async def fetch_sync_history(
        self,
        pool_id: HederaEntityId,
        *,
        since_utc: datetime,
        until_utc: datetime,
    ) -> PoolSyncHistory:
        if until_utc - since_utc > timedelta(seconds=MIRROR_MAX_LOOKBACK_SECONDS):
            raise InfrastructureUnavailableError(
                "Pool history window exceeds the 6-day lookback supported by Mirror Node logs.",
                dependency="mirror_node",
            )
        cache_key = (pool_id, int((until_utc - since_utc).total_seconds()))
        cached = self._cache.get(cache_key)
        if cached is not None and (time.monotonic() - cached[0]) <= self.cache_ttl_seconds:
            return cached[1]

        path: str | None = f"/api/v1/contracts/{pool_id}/results/logs"
        params: list[tuple[str, str]] | None = [
            ("topic0", SYNC_EVENT_TOPIC0),
            ("timestamp", f"gte:{int(since_utc.timestamp())}.000000000"),
            ("timestamp", f"lte:{int(until_utc.timestamp())}.999999999"),
            ("order", "desc"),
            ("limit", str(MIRROR_LOGS_PAGE_LIMIT)),
        ]
        newest_first: list[PoolSyncEvent] = []
        truncated = False
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout_seconds,
                headers={"User-Agent": "SentinelDesk/0.1"},
                transport=self._transport,
            ) as client:
                for _page in range(self.max_pages):
                    if path is None:
                        break
                    resp = await client.get(path, params=params)
                    if resp.status_code != 200:
                        raise InfrastructureUnavailableError(
                            f"Mirror Node contract logs returned HTTP {resp.status_code}",
                            dependency="mirror_node",
                        )
                    body = resp.json()
                    newest_first.extend(parse_sync_log(log) for log in body.get("logs") or [])
                    # `links.next` already carries the full query string for the next page.
                    path = (body.get("links") or {}).get("next")
                    params = None
                truncated = path is not None
        except InfrastructureUnavailableError:
            raise
        except Exception as exc:
            raise InfrastructureUnavailableError(
                f"Mirror Node pool history error: {exc}",
                dependency="mirror_node",
            ) from exc

        history = PoolSyncHistory(events=tuple(reversed(newest_first)), truncated=truncated)
        self._cache[cache_key] = (time.monotonic(), history)
        return history


# Signed HBAR-side swap sizes (tinybars) replayed against the offline pool; positive buys
# SAUCE. Sized so the synthetic path lands in the NORMAL regime (about 60 bps realized).
_SYNTHETIC_SWAPS_TINYBARS: tuple[int, ...] = (
    9_000_000_000,
    -8_000_000_000,
    10_000_000_000,
    -11_000_000_000,
    9_500_000_000,
    -9_500_000_000,
)


def build_synthetic_history(
    *,
    until_utc: datetime,
    reserve0: int = 7_535_306_521_903,
    reserve1: int = 4_296_611_444_406,
    swaps_token0: tuple[int, ...] = _SYNTHETIC_SWAPS_TINYBARS,
    spacing_seconds: int = 3_000,
) -> PoolSyncHistory:
    """Replay constant-product swaps to build a deterministic offline reserve path."""
    events: list[PoolSyncEvent] = []
    r0, r1 = reserve0, reserve1
    start = until_utc.timestamp() - spacing_seconds * (len(swaps_token0) + 1)
    events.append(PoolSyncEvent(consensus_seconds=start, reserve0=r0, reserve1=r1))
    for idx, delta0 in enumerate(swaps_token0, start=1):
        invariant = r0 * r1
        r0 = r0 + delta0
        r1 = invariant // r0
        events.append(
            PoolSyncEvent(
                consensus_seconds=start + spacing_seconds * idx,
                reserve0=r0,
                reserve1=r1,
            )
        )
    return PoolSyncHistory(events=tuple(events))


class FakePoolHistory:
    """Deterministic offline pool history with fault injection."""

    def __init__(
        self,
        *,
        history: PoolSyncHistory | None = None,
        fail_with: Exception | None = None,
    ) -> None:
        self.history = history
        self.fail_with = fail_with

    async def fetch_sync_history(
        self,
        pool_id: HederaEntityId,
        *,
        since_utc: datetime,
        until_utc: datetime,
    ) -> PoolSyncHistory:
        _ = (pool_id, since_utc)
        if self.fail_with is not None:
            raise self.fail_with
        if self.history is not None:
            return self.history
        return build_synthetic_history(until_utc=until_utc)
