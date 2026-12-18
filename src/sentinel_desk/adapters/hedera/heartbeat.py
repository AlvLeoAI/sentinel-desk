"""On-chain heartbeat: the agent schedules its own next wake-up on Hedera's Schedule Service.

Each tick is a long-term scheduled transaction (HIP-423, `wait_for_expiry=True`) that submits a
tick message to the HCS audit topic at a chosen consensus time. The cadence therefore lives on
the ledger, where anyone can see when the agent is due to act and when it actually did.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx

from sentinel_desk.adapters.hedera._optional import require_hedera_extra
from sentinel_desk.adapters.hedera.hcs_anchor import (
    build_testnet_client,
    parse_hedera_private_key,
)
from sentinel_desk.adapters.hedera.receipts import require_success
from sentinel_desk.domain.errors import InfrastructureUnavailableError
from sentinel_desk.domain.models import HederaEntityId, canonical_json
from sentinel_desk.domain.ports import ClockPort, HeartbeatTick, HeartbeatTickStatus

try:
    from hiero_sdk_python import (
        AccountId,
        ScheduleCreateTransaction,
        ScheduleDeleteTransaction,
        ScheduleId,
        TopicId,
        TopicMessageSubmitTransaction,
    )
    from hiero_sdk_python.timestamp import Timestamp

    _HEDERA_SDK_AVAILABLE = True
except ImportError:  # pragma: no cover - optional legacy hedera extra
    AccountId = None  # type: ignore[assignment]
    ScheduleCreateTransaction = None  # type: ignore[assignment]
    ScheduleDeleteTransaction = None  # type: ignore[assignment]
    ScheduleId = None  # type: ignore[assignment]
    TopicId = None  # type: ignore[assignment]
    TopicMessageSubmitTransaction = None  # type: ignore[assignment]
    Timestamp = None  # type: ignore[assignment]
    _HEDERA_SDK_AVAILABLE = False

TICK_PROTOCOL = "sentinel-desk-tick-v1"
TICK_MEMO_PREFIX = "SentinelDesk TICK "


def hashscan_schedule_url(schedule_id: str) -> str:
    return f"https://hashscan.io/testnet/schedule/{schedule_id}"


def tick_memo(tick_number: int) -> str:
    return f"{TICK_MEMO_PREFIX}{tick_number}"


def parse_tick_number(memo: str) -> int | None:
    """Return the tick number encoded in a schedule memo, or None for any other schedule."""
    if not memo.startswith(TICK_MEMO_PREFIX):
        return None
    suffix = memo[len(TICK_MEMO_PREFIX) :].strip()
    return int(suffix) if suffix.isdigit() else None


def _parse_consensus_timestamp(raw: object) -> datetime | None:
    """Parse a Mirror Node 'seconds.nanoseconds' timestamp, keeping sub-second precision."""
    if raw is None:
        return None
    return datetime.fromtimestamp(float(str(raw)), tz=UTC)


class LiveHederaHeartbeatScheduler:
    """Schedules, inspects, and cancels heartbeat ticks on Hedera Testnet."""

    def __init__(
        self,
        *,
        topic_id: HederaEntityId,
        agent_account_id: HederaEntityId,
        agent_private_key: str,
        agent_uaid: str,
        mirror_base_url: str,
        sync_timeout_seconds: float = 20.0,
        mirror_timeout_seconds: float = 6.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.topic_id = topic_id
        self.agent_account_id = agent_account_id
        self.agent_private_key = agent_private_key
        self.agent_uaid = agent_uaid
        self.mirror_base_url = mirror_base_url.rstrip("/")
        self.sync_timeout_seconds = sync_timeout_seconds
        self.mirror_timeout_seconds = mirror_timeout_seconds
        self._transport = transport

    def _schedule_sync(
        self,
        tick_number: int,
        execute_at: datetime,
        now_utc: datetime,
    ) -> HeartbeatTick:
        require_hedera_extra("LiveHederaHeartbeatScheduler", available=_HEDERA_SDK_AVAILABLE)
        client = build_testnet_client(self.agent_account_id, self.agent_private_key)
        try:
            agent_key = parse_hedera_private_key(self.agent_private_key)
            message = canonical_json(
                {
                    "p": TICK_PROTOCOL,
                    "tick": tick_number,
                    "agent_uaid": self.agent_uaid,
                    "execute_at": execute_at.isoformat(),
                }
            )
            tick_message = TopicMessageSubmitTransaction(
                topic_id=TopicId.from_string(self.topic_id),
                message=message,
            )
            sched_tx = (
                ScheduleCreateTransaction()
                .set_scheduled_transaction(tick_message)
                .set_payer_account_id(AccountId.from_string(self.agent_account_id))
                # The agent keeps the admin key so an operator stop can delete a pending tick.
                .set_admin_key(agent_key.public_key())
                .set_schedule_memo(tick_memo(tick_number))
                .set_expiration_time(Timestamp(int(execute_at.timestamp()), 0))
                # Without this the tick would fire at once: the agent's signature is all it needs.
                .set_wait_for_expiry(True)
            )
            receipt = sched_tx.execute(client)
            require_success(receipt.status, f"ScheduleCreate for tick {tick_number}")
            schedule_id = str(receipt.schedule_id)
            return HeartbeatTick(
                tick_number=tick_number,
                schedule_id=schedule_id,
                execute_at=execute_at.replace(microsecond=0),
                created_at=now_utc,
                hashscan_url=hashscan_schedule_url(schedule_id),
            )
        finally:
            client.close()

    async def schedule_tick(
        self,
        *,
        tick_number: int,
        execute_at: datetime,
        now_utc: datetime,
    ) -> HeartbeatTick:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._schedule_sync, tick_number, execute_at, now_utc),
                timeout=self.sync_timeout_seconds,
            )
        except InfrastructureUnavailableError:
            raise
        except Exception as exc:
            raise InfrastructureUnavailableError(
                f"Failed to schedule heartbeat tick {tick_number} on Hedera: {exc}",
                dependency="hedera_schedule",
            ) from exc

    def _cancel_sync(self, schedule_id: HederaEntityId) -> None:
        require_hedera_extra("LiveHederaHeartbeatScheduler", available=_HEDERA_SDK_AVAILABLE)
        client = build_testnet_client(self.agent_account_id, self.agent_private_key)
        try:
            receipt = ScheduleDeleteTransaction(
                schedule_id=ScheduleId.from_string(schedule_id)
            ).execute(client)
            require_success(receipt.status, f"ScheduleDelete for {schedule_id}")
        finally:
            client.close()

    async def cancel_tick(self, schedule_id: HederaEntityId) -> None:
        try:
            await asyncio.wait_for(
                asyncio.to_thread(self._cancel_sync, schedule_id),
                timeout=self.sync_timeout_seconds,
            )
        except InfrastructureUnavailableError:
            raise
        except Exception as exc:
            raise InfrastructureUnavailableError(
                f"Failed to delete heartbeat schedule {schedule_id}: {exc}",
                dependency="hedera_schedule",
            ) from exc

    async def _mirror_get(
        self,
        path: str,
        params: dict[str, str] | None = None,
        *,
        allow_missing: bool = False,
    ) -> dict | None:
        try:
            async with httpx.AsyncClient(
                base_url=self.mirror_base_url,
                timeout=self.mirror_timeout_seconds,
                headers={"User-Agent": "SentinelDesk/0.1"},
                transport=self._transport,
            ) as client:
                resp = await client.get(path, params=params)
        except Exception as exc:
            raise InfrastructureUnavailableError(
                f"Mirror Node schedule lookup error: {exc}",
                dependency="mirror_node",
            ) from exc
        if allow_missing and resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise InfrastructureUnavailableError(
                f"Mirror Node schedule lookup returned HTTP {resp.status_code}",
                dependency="mirror_node",
            )
        body = resp.json()
        if not isinstance(body, dict):
            raise InfrastructureUnavailableError(
                "Mirror Node schedule lookup returned an unexpected payload.",
                dependency="mirror_node",
            )
        return body

    async def fetch_tick_status(self, schedule_id: HederaEntityId) -> HeartbeatTickStatus:
        body = await self._mirror_get(f"/api/v1/schedules/{schedule_id}", allow_missing=True)
        if body is None:
            # The Mirror Node indexes a new schedule a few seconds after consensus; until then
            # the tick is simply not executed yet.
            return HeartbeatTickStatus(schedule_id=schedule_id)
        return HeartbeatTickStatus(
            schedule_id=schedule_id,
            executed_at=_parse_consensus_timestamp(body.get("executed_timestamp")),
            deleted=bool(body.get("deleted")),
        )

    async def find_latest_tick(self) -> HeartbeatTick | None:
        """Most recent tick this agent scheduled, so a restart can adopt a pending one."""
        body = await self._mirror_get(
            "/api/v1/schedules",
            params={"account.id": self.agent_account_id, "order": "desc", "limit": "25"},
        )
        for entry in (body or {}).get("schedules") or []:
            tick_number = parse_tick_number(str(entry.get("memo") or ""))
            execute_at = _parse_consensus_timestamp(entry.get("expiration_time"))
            created_at = _parse_consensus_timestamp(entry.get("consensus_timestamp"))
            if tick_number is None or execute_at is None or created_at is None:
                continue
            schedule_id = str(entry["schedule_id"])
            return HeartbeatTick(
                tick_number=tick_number,
                schedule_id=schedule_id,
                execute_at=execute_at,
                created_at=created_at,
                hashscan_url=hashscan_schedule_url(schedule_id),
            )
        return None


class FakeHeartbeatScheduler:
    """Offline scheduler: a tick counts as executed once the clock reaches its time."""

    def __init__(self, *, clock: ClockPort, fail_with: Exception | None = None) -> None:
        self.clock = clock
        self.fail_with = fail_with
        self.ticks: dict[str, HeartbeatTick] = {}
        self.cancelled: set[str] = set()
        # Lets a test make the "network" execute a tick at a time other than the planned one.
        self.forced_executed_at: dict[str, datetime] = {}
        self._seq = 0

    async def schedule_tick(
        self,
        *,
        tick_number: int,
        execute_at: datetime,
        now_utc: datetime,
    ) -> HeartbeatTick:
        if self.fail_with is not None:
            raise self.fail_with
        self._seq += 1
        schedule_id = f"0.0.{9_100_000 + self._seq}"
        tick = HeartbeatTick(
            tick_number=tick_number,
            schedule_id=schedule_id,
            execute_at=execute_at,
            created_at=now_utc,
            hashscan_url=hashscan_schedule_url(schedule_id),
        )
        self.ticks[schedule_id] = tick
        return tick

    async def fetch_tick_status(self, schedule_id: HederaEntityId) -> HeartbeatTickStatus:
        if self.fail_with is not None:
            raise self.fail_with
        tick = self.ticks[schedule_id]
        if schedule_id in self.cancelled:
            return HeartbeatTickStatus(schedule_id=schedule_id, deleted=True)
        forced = self.forced_executed_at.get(schedule_id)
        if forced is not None:
            return HeartbeatTickStatus(schedule_id=schedule_id, executed_at=forced)
        executed = tick.execute_at if self.clock.now_utc() >= tick.execute_at else None
        return HeartbeatTickStatus(schedule_id=schedule_id, executed_at=executed)

    async def find_latest_tick(self) -> HeartbeatTick | None:
        if not self.ticks:
            return None
        return max(self.ticks.values(), key=lambda t: t.tick_number)

    async def cancel_tick(self, schedule_id: HederaEntityId) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.cancelled.add(schedule_id)
