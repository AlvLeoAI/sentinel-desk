"""Strict HTTP DTOs for SentinelDesk FastAPI routes."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from sentinel_desk.domain.models import ExecutionStatus, Identifier, MarketRegime


class RunCycleRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: Identifier | None = None
    scenario_hint: str | None = Field(default=None, max_length=400)
    # Dry-Run stress scenarios only; live cycles always use the measured signal & real history.
    regime_override: MarketRegime | None = None
    simulate_prior_structuring: bool = False
    dry_run: bool = False
    operator_pin: str | None = Field(default=None, max_length=128)


class PublishIdentityRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operator_pin: str | None = Field(default=None, max_length=128)


class HeartbeatControlRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operator_pin: str | None = Field(default=None, max_length=128)


class GuardianSignRequestDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    guardian_pin: str = Field(min_length=1, max_length=128)


class ErrorResponseDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    execution_status: ExecutionStatus = ExecutionStatus.ERROR
    error_code: str
    message: str
    dependency: str | None = None
