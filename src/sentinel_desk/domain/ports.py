"""Hexagonal capability ports for SentinelDesk.

All external I/O (Hedera Mirror Node, SaucerSwap, Blocky402 x402, HCS, Gemini ADK,
SQLite WAL, wall clock) lives behind these Protocol contracts so domain logic
remains 100% pure, testable offline, and swappable across Live / Replay / Fake modes.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Protocol

from sentinel_desk.domain.models import (
    BaseUnits,
    CycleState,
    FrozenModel,
    GuardrailDecision,
    HederaEntityId,
    HexHash,
    HistoricalSwap,
    Identifier,
    MirrorAccountSnapshot,
    PoolSnapshot,
    PositiveBaseUnits,
    TradeMandate,
    TradeProposal,
    X402SignalReceipt,
)


class SwapExecutionResult(FrozenModel):
    tx_hash: str
    status: Literal["SETTLED", "FAILED", "UNKNOWN"]
    amount_in_base_units: PositiveBaseUnits
    amount_out_base_units: BaseUnits
    router_id: HederaEntityId
    executed_at: datetime
    hashscan_url: str
    error_detail: str | None = None


class ScheduleProposalResult(FrozenModel):
    schedule_id: HederaEntityId
    transaction_id: str
    status: Literal["SCHEDULED", "FAILED"]
    memo: str
    created_at: datetime
    hashscan_url: str


class ScheduleSignResult(FrozenModel):
    schedule_id: HederaEntityId
    sign_transaction_id: str
    executed: bool
    signed_by: HederaEntityId
    signed_at: datetime
    hashscan_url: str


class HcsAnchorResult(FrozenModel):
    status: Literal["ANCHORED", "PENDING_RETRY"]
    topic_id: HederaEntityId
    sequence_number: int | None = None
    consensus_timestamp: str | None = None
    payload_sha256: HexHash
    hashscan_url: str | None = None
    retry_reason: str | None = None


class HcsIdentityManifest(FrozenModel):
    standard: Literal["HCS-14"] = "HCS-14"
    uaid: str
    agent_account_id: HederaEntityId
    guardian_account_id: HederaEntityId
    network: Literal["hedera:testnet", "mock:local"]
    router_id: HederaEntityId
    mandate_id: Identifier
    mandate_hash: HexHash
    published_at: datetime


class CycleAuditRecord(FrozenModel):
    cycle_id: Identifier
    idempotency_key: Identifier
    agent_uaid: str
    state: CycleState
    mandate_id: Identifier
    mandate_hash: HexHash
    mirror_snapshot: MirrorAccountSnapshot
    pool_snapshot: PoolSnapshot
    x402_signal: X402SignalReceipt
    proposal: TradeProposal
    decision: GuardrailDecision
    swap_result: SwapExecutionResult | None = None
    schedule_result: ScheduleProposalResult | None = None
    schedule_sign_result: ScheduleSignResult | None = None
    hcs_anchor: HcsAnchorResult | None = None
    created_at: datetime
    # Hedera schedule whose on-chain execution triggered this cycle (heartbeat ticks only).
    trigger_schedule_id: HederaEntityId | None = None


class HeartbeatTick(FrozenModel):
    """A wake-up the agent scheduled for itself on Hedera's Schedule Service."""

    tick_number: int
    schedule_id: HederaEntityId
    execute_at: datetime
    created_at: datetime
    hashscan_url: str


class HeartbeatTickStatus(FrozenModel):
    """On-chain state of a scheduled tick as reported by the Mirror Node."""

    schedule_id: HederaEntityId
    executed_at: datetime | None = None
    deleted: bool = False


class ClockPort(Protocol):
    def now_utc(self) -> datetime: ...


class MirrorNodePort(Protocol):
    async def fetch_account_snapshot(
        self,
        account_id: HederaEntityId,
        *,
        expected_tokens: tuple[HederaEntityId, ...],
        now_utc: datetime,
    ) -> MirrorAccountSnapshot: ...


class MarketOraclePort(Protocol):
    async def fetch_pool_snapshot(
        self,
        pool_id: HederaEntityId,
        router_id: HederaEntityId,
        token_in: HederaEntityId,
        token_out: HederaEntityId,
        now_utc: datetime,
    ) -> PoolSnapshot: ...


class X402SignalPort(Protocol):
    async def purchase_market_signal(
        self,
        *,
        pool: PoolSnapshot,
        cycle_id: Identifier,
        now_utc: datetime,
    ) -> X402SignalReceipt: ...


class HeartbeatSchedulerPort(Protocol):
    async def schedule_tick(
        self,
        *,
        tick_number: int,
        execute_at: datetime,
        now_utc: datetime,
    ) -> HeartbeatTick: ...

    async def fetch_tick_status(self, schedule_id: HederaEntityId) -> HeartbeatTickStatus: ...

    async def find_latest_tick(self) -> HeartbeatTick | None: ...

    async def cancel_tick(self, schedule_id: HederaEntityId) -> None: ...


class LlmStrategistPort(Protocol):
    async def propose_trade(
        self,
        *,
        mandate: TradeMandate,
        mirror: MirrorAccountSnapshot,
        pool: PoolSnapshot,
        signal: X402SignalReceipt,
        recent_swaps: tuple[HistoricalSwap, ...],
        now_utc: datetime,
        scenario_hint: str | None = None,
    ) -> TradeProposal: ...


class DeFiExecutionPort(Protocol):
    async def execute_swap(
        self,
        *,
        proposal: TradeProposal,
        min_amount_out_base_units: BaseUnits,
        deadline_epoch: int,
        cycle_id: Identifier,
        now_utc: datetime,
    ) -> SwapExecutionResult: ...

    async def create_scheduled_approval(
        self,
        *,
        proposal: TradeProposal,
        decision: GuardrailDecision,
        cycle_id: Identifier,
        memo: str,
        now_utc: datetime,
    ) -> ScheduleProposalResult: ...

    async def guardian_sign_schedule(
        self,
        *,
        schedule_id: HederaEntityId,
        guardian_account_id: HederaEntityId,
        now_utc: datetime,
    ) -> ScheduleSignResult: ...


class HcsAnchorPort(Protocol):
    async def publish_identity_manifest(
        self, manifest: HcsIdentityManifest
    ) -> HcsAnchorResult: ...

    async def anchor_decision(
        self,
        *,
        cycle_id: Identifier,
        agent_uaid: str,
        payload: dict[str, object],
    ) -> HcsAnchorResult: ...


class LedgerRepositoryPort(Protocol):
    def get_by_idempotency_key(self, idempotency_key: Identifier) -> CycleAuditRecord | None: ...

    def list_recent_swaps(
        self,
        *,
        token_in: HederaEntityId,
        since_utc: datetime,
    ) -> tuple[HistoricalSwap, ...]: ...

    def reserve_cycle(
        self,
        *,
        cycle_id: Identifier,
        idempotency_key: Identifier,
        request_hash: HexHash,
        token_in: HederaEntityId,
        amount_in_base_units: BaseUnits,
        now_utc: datetime,
    ) -> None: ...

    def save_cycle_record(self, record: CycleAuditRecord) -> None: ...

    def get_cycle(self, cycle_id: Identifier) -> CycleAuditRecord | None: ...

    def list_cycles(self, *, limit: int = 25) -> tuple[CycleAuditRecord, ...]: ...

    def enqueue_hcs_retry(
        self, *, cycle_id: Identifier, payload_json: str, now_utc: datetime
    ) -> None: ...
