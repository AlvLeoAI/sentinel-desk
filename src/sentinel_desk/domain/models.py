"""Strict, frozen domain contracts for SentinelDesk.

All monetary quantities are exact integers in smallest base units (tinybars at 10^8,
SAUCE/USDC at 10^6) and basis points (10_000 bps = 100%). Floats are rejected.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_BASE_UNITS = 9_000_000_000_000_000  # Safe ceiling below SQLite signed 64-bit max
HederaEntityId = Annotated[str, Field(pattern=r"^0\.0\.[1-9][0-9]*$")]
Identifier = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.:-]+$")]
HexHash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
BaseUnits = Annotated[int, Field(strict=True, ge=0, le=MAX_BASE_UNITS)]
PositiveBaseUnits = Annotated[int, Field(strict=True, gt=0, le=MAX_BASE_UNITS)]
BasisPoints = Annotated[int, Field(strict=True, ge=0, le=10_000)]


class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def canonical_json(value: BaseModel | dict[str, object]) -> str:
    """Serialize deterministically for cryptographic hashing."""
    data = value.model_dump(mode="json") if isinstance(value, BaseModel) else value
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_digest(value: BaseModel | dict[str, object]) -> str:
    """Compute lowercase hex SHA-256 over canonical JSON representation."""
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


class Verdict(StrEnum):
    APPROVED = "APPROVED"
    REFER = "REFER"
    DECLINED = "DECLINED"


class ExecutionStatus(StrEnum):
    OK = "OK"
    DEGRADED = "DEGRADED"
    ERROR = "ERROR"


class CycleState(StrEnum):
    PROPOSED = "PROPOSED"
    RESERVED = "RESERVED"
    EXECUTING = "EXECUTING"
    SETTLED = "SETTLED"
    SCHEDULED = "SCHEDULED"
    SCHEDULE_EXECUTED = "SCHEDULE_EXECUTED"
    HOLD_RECORDED = "HOLD_RECORDED"
    DECLINED = "DECLINED"
    UNKNOWN = "UNKNOWN"


class MarketRegime(StrEnum):
    LOW_VOL = "LOW_VOL"
    NORMAL = "NORMAL"
    HIGH_VOL = "HIGH_VOL"
    THIN_LIQUIDITY = "THIN_LIQUIDITY"


class TradeAction(StrEnum):
    SWAP = "SWAP"
    HOLD = "HOLD"


class RuleId(StrEnum):
    R1_MANDATE_ACTIVE = "R1_MANDATE_ACTIVE"
    R2_PAIR_AND_ACCOUNT_READY = "R2_PAIR_AND_ACCOUNT_READY"
    R3_MAX_SLIPPAGE_EXCEEDED = "R3_MAX_SLIPPAGE_EXCEEDED"
    R4_HARD_PER_TRADE_CAP = "R4_HARD_PER_TRADE_CAP"
    R5_ROLLING_WINDOW_CAP = "R5_ROLLING_WINDOW_CAP"
    R6_POSSIBLE_STRUCTURING = "R6_POSSIBLE_STRUCTURING"
    R7_HITL_ESCALATION = "R7_HITL_ESCALATION"


class AllowedPair(FrozenModel):
    token_in: HederaEntityId
    token_out: HederaEntityId
    router_id: HederaEntityId
    pool_id: HederaEntityId
    token_in_symbol: str = Field(min_length=1, max_length=16)
    token_out_symbol: str = Field(min_length=1, max_length=16)
    token_in_decimals: Annotated[int, Field(strict=True, ge=0, le=18)]
    token_out_decimals: Annotated[int, Field(strict=True, ge=0, le=18)]


class TradeMandate(FrozenModel):
    mandate_id: Identifier
    agent_account_id: HederaEntityId
    guardian_account_id: HederaEntityId
    allowed_pairs: tuple[AllowedPair, ...] = Field(min_length=1)
    auto_approve_limit_base_units: PositiveBaseUnits
    hard_per_trade_limit_base_units: PositiveBaseUnits
    rolling_window_limit_base_units: PositiveBaseUnits
    rolling_window_seconds: Annotated[int, Field(strict=True, ge=60, le=31_536_000)]
    max_slippage_bps: BasisPoints
    max_price_impact_bps: BasisPoints
    valid_from: datetime
    valid_until: datetime
    revoked: bool = False

    @model_validator(mode="after")
    def validate_bounds(self) -> TradeMandate:
        if self.valid_from.tzinfo is None or self.valid_until.tzinfo is None:
            raise ValueError("Mandate timestamps must be timezone-aware UTC datetimes")
        if self.valid_until <= self.valid_from:
            raise ValueError("valid_until must be strictly after valid_from")
        if self.auto_approve_limit_base_units > self.hard_per_trade_limit_base_units:
            raise ValueError("auto_approve_limit cannot exceed hard_per_trade_limit")
        if self.hard_per_trade_limit_base_units > self.rolling_window_limit_base_units:
            raise ValueError("hard_per_trade_limit cannot exceed rolling_window_limit")
        return self


class MirrorAccountSnapshot(FrozenModel):
    account_id: HederaEntityId
    hbar_tinybars: BaseUnits
    token_balances: dict[HederaEntityId, BaseUnits]
    associated_tokens: frozenset[HederaEntityId]
    consensus_timestamp: datetime
    fetched_at: datetime


class PoolSnapshot(FrozenModel):
    pool_id: HederaEntityId
    router_id: HederaEntityId
    token_in: HederaEntityId
    token_out: HederaEntityId
    token_in_symbol: str
    token_out_symbol: str
    reserve_in_base_units: PositiveBaseUnits
    reserve_out_base_units: PositiveBaseUnits
    spot_price_scaled_1e8: PositiveBaseUnits
    observed_at: datetime


class X402SignalReceipt(FrozenModel):
    signal_id: Identifier
    provider_url: str = Field(min_length=1, max_length=512)
    regime: MarketRegime
    volatility_bps: BasisPoints
    recommended_bias: Literal["ACCUMULATE", "HOLD", "CAUTION"]
    summary: str = Field(min_length=1, max_length=600)
    payment_network: Literal["hedera:testnet", "mock:local"]
    payment_amount_tinybars: BaseUnits
    payment_tx_id: str = Field(min_length=1, max_length=128)
    facilitator_url: str = Field(min_length=1, max_length=512)
    received_at: datetime
    # Measured pool price-path evidence behind `regime` (defaults keep older records loadable).
    window_seconds: int = Field(default=0, strict=True, ge=0, le=604_800)
    sample_count: int = Field(default=0, strict=True, ge=0, le=1_000_000)
    price_range_bps: BasisPoints = 0
    max_move_bps: BasisPoints = 0
    net_drift_bps: int = Field(default=0, strict=True, ge=-10_000, le=10_000)
    # True only in Dry-Run when an operator forced `regime` for a stress scenario.
    regime_simulated: bool = False


class TradeProposal(FrozenModel):
    action: TradeAction
    token_in: HederaEntityId
    token_out: HederaEntityId
    router_id: HederaEntityId
    amount_in_base_units: BaseUnits
    max_slippage_bps: BasisPoints
    thesis: str = Field(min_length=1, max_length=800)
    cited_signal_id: Identifier
    # The strategist forwarded an operator order it would not place itself. Dissent can only
    # add a human review (R7); it never approves, resizes, or blocks a trade on its own.
    strategist_dissent: bool = False

    @model_validator(mode="after")
    def validate_action_amount(self) -> TradeProposal:
        if self.action == TradeAction.SWAP and self.amount_in_base_units <= 0:
            raise ValueError("SWAP proposals must have strictly positive amount_in_base_units")
        if self.action == TradeAction.HOLD and self.amount_in_base_units != 0:
            raise ValueError("HOLD proposals must have amount_in_base_units == 0")
        return self


class HistoricalSwap(FrozenModel):
    cycle_id: Identifier
    token_in: HederaEntityId
    amount_in_base_units: PositiveBaseUnits
    executed_at: datetime
    verdict: Verdict


class RuleFinding(FrozenModel):
    rule_id: RuleId
    outcome: Literal["REFER", "DECLINED"]
    detail: str = Field(min_length=1, max_length=400)


class GuardrailDecision(FrozenModel):
    verdict: Verdict
    primary_rule: RuleId | None = None
    findings: tuple[RuleFinding, ...]
    expected_amount_out_base_units: BaseUnits
    min_amount_out_base_units: BaseUnits
    estimated_price_impact_bps: BasisPoints
    mandate_hash: HexHash
    proposal_hash: HexHash
    is_hold: bool = False
