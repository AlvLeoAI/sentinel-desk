"""Hedera Mirror Node adapter with consensus freshness guard and token association checks."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from sentinel_desk.domain.errors import InfrastructureUnavailableError, MirrorNodeStaleError
from sentinel_desk.domain.models import HederaEntityId, MirrorAccountSnapshot


def _parse_hedera_timestamp(ts_raw: str) -> datetime:
    """Parse Hedera consensus timestamp 'seconds.nanoseconds' to UTC datetime."""
    seconds_str = ts_raw.split(".", 1)[0]
    return datetime.fromtimestamp(int(seconds_str), tz=UTC)


class LiveMirrorNodeClient:
    """Async Hedera Mirror Node REST client enforcing consensus freshness."""

    def __init__(
        self,
        base_url: str,
        *,
        max_lag_seconds: int = 30,
        timeout_seconds: float = 4.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.max_lag_seconds = max_lag_seconds
        self.timeout_seconds = timeout_seconds
        self._transport = transport

    async def fetch_account_snapshot(
        self,
        account_id: HederaEntityId,
        *,
        expected_tokens: tuple[HederaEntityId, ...],
        now_utc: datetime,
    ) -> MirrorAccountSnapshot:
        headers = {"User-Agent": "SentinelDesk/0.1"}
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout_seconds,
                headers=headers,
                transport=self._transport,
            ) as client:
                blocks_resp = await client.get(
                    "/api/v1/blocks", params={"limit": 1, "order": "desc"}
                )
                if blocks_resp.status_code != 200:
                    raise InfrastructureUnavailableError(
                        f"Mirror Node /blocks returned HTTP {blocks_resp.status_code}",
                        dependency="mirror_node",
                    )
                blocks = blocks_resp.json().get("blocks") or []
                if not blocks:
                    raise InfrastructureUnavailableError(
                        "Mirror Node returned empty block head.",
                        dependency="mirror_node",
                    )
                head_ts_raw = blocks[0]["timestamp"]["to"]
                consensus_ts = _parse_hedera_timestamp(head_ts_raw)
                lag_seconds = (now_utc - consensus_ts).total_seconds()
                if lag_seconds > self.max_lag_seconds:
                    raise MirrorNodeStaleError(
                        f"Mirror Node consensus head is {lag_seconds:.1f}s behind "
                        f"(max {self.max_lag_seconds}s).",
                        dependency="mirror_node",
                    )

                acct_resp = await client.get(f"/api/v1/accounts/{account_id}")
                if acct_resp.status_code != 200:
                    raise InfrastructureUnavailableError(
                        f"Mirror Node account lookup returned HTTP {acct_resp.status_code}",
                        dependency="mirror_node",
                    )
                acct_data = acct_resp.json()
                hbar_tinybars = int(acct_data.get("balance", {}).get("balance", 0))

                tokens_resp = await client.get(
                    f"/api/v1/accounts/{account_id}/tokens", params={"limit": 100}
                )
                if tokens_resp.status_code != 200:
                    raise InfrastructureUnavailableError(
                        f"Mirror Node token lookup returned HTTP {tokens_resp.status_code}",
                        dependency="mirror_node",
                    )
                tokens_list = tokens_resp.json().get("tokens") or []
                token_balances: dict[str, int] = {}
                associated: set[str] = set()
                for entry in tokens_list:
                    tid = entry.get("token_id")
                    if tid:
                        associated.add(tid)
                        token_balances[tid] = int(entry.get("balance", 0))

                # Ensure native/expected token lookup metadata stays typed
                _ = expected_tokens
                return MirrorAccountSnapshot(
                    account_id=account_id,
                    hbar_tinybars=hbar_tinybars,
                    token_balances=token_balances,
                    associated_tokens=frozenset(associated),
                    consensus_timestamp=consensus_ts,
                    fetched_at=now_utc,
                )
        except (MirrorNodeStaleError, InfrastructureUnavailableError):
            raise
        except Exception as exc:
            raise InfrastructureUnavailableError(
                f"Mirror Node request error: {exc}",
                dependency="mirror_node",
            ) from exc

    async def fetch_topic_messages(
        self,
        topic_id: HederaEntityId,
        *,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Read recent consensus messages directly from Hedera Mirror Node."""
        headers = {"User-Agent": "SentinelDesk/0.1"}
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                timeout=self.timeout_seconds,
                headers=headers,
                transport=self._transport,
            ) as client:
                resp = await client.get(
                    f"/api/v1/topics/{topic_id}/messages",
                    params={"limit": max(1, min(limit, 25)), "order": "desc"},
                )
                if resp.status_code != 200:
                    return []
                items = resp.json().get("messages") or []
        except Exception:
            return []

        decoded: list[dict[str, Any]] = []
        for item in items:
            raw_b64 = item.get("message", "")
            parsed: Any
            try:
                text = base64.b64decode(raw_b64).decode("utf-8", errors="replace")
                parsed = json.loads(text)
            except Exception:
                parsed = {"raw": raw_b64}
            decoded.append(
                {
                    "sequence_number": item.get("sequence_number"),
                    "consensus_timestamp": item.get("consensus_timestamp"),
                    "running_hash": item.get("running_hash"),
                    "payload": parsed,
                }
            )
        return decoded


class FakeMirrorNodeClient:
    """Deterministic offline Mirror Node adapter supporting fault injection."""

    def __init__(
        self,
        *,
        hbar_tinybars: int = 10_000_000_000,
        token_balances: dict[str, int] | None = None,
        associated_tokens: frozenset[str] | None = None,
        fail_with: Exception | None = None,
    ) -> None:
        self.hbar_tinybars = hbar_tinybars
        self.token_balances = token_balances or {"0.0.1183558": 50_000_000}
        self.associated_tokens = associated_tokens or frozenset({"0.0.15058", "0.0.1183558"})
        self.fail_with = fail_with

    async def fetch_account_snapshot(
        self,
        account_id: HederaEntityId,
        *,
        expected_tokens: tuple[HederaEntityId, ...],
        now_utc: datetime,
    ) -> MirrorAccountSnapshot:
        _ = expected_tokens
        if self.fail_with is not None:
            raise self.fail_with
        return MirrorAccountSnapshot(
            account_id=account_id,
            hbar_tinybars=self.hbar_tinybars,
            token_balances=dict(self.token_balances),
            associated_tokens=self.associated_tokens,
            consensus_timestamp=now_utc - timedelta(seconds=2),
            fetched_at=now_utc,
        )

    async def fetch_topic_messages(
        self,
        topic_id: HederaEntityId,
        *,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        _ = (topic_id, limit)
        return []
