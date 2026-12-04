"""Typed error hierarchy for SentinelDesk.

Domain guardrails return closed verdicts (APPROVED / REFER / DECLINED).
Infrastructure, configuration, and conflict failures raise SentinelError subclasses
so they are mapped explicitly to HTTP 4xx/5xx and never disguised as policy verdicts.
"""

from __future__ import annotations


class SentinelError(Exception):
    """Base error for explicit transport mapping."""

    http_status: int = 500
    error_code: str = "INTERNAL_ERROR"

    def __init__(self, message: str, *, dependency: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.dependency = dependency


class NetworkGuardError(SentinelError):
    """Raised when an unsafe network (e.g. mainnet in v0.1) is configured."""

    http_status = 500
    error_code = "UNSAFE_NETWORK_CONFIGURATION"


class InfrastructureUnavailableError(SentinelError):
    """Raised when a core dependency (Mirror Node, Oracle, x402, DB, LLM) fails."""

    http_status = 503
    error_code = "SYSTEM_ERROR"


class MirrorNodeStaleError(InfrastructureUnavailableError):
    """Raised when Hedera Mirror Node consensus head exceeds freshness limit."""

    error_code = "MIRROR_NODE_STALE"


class IdempotencyConflictError(SentinelError):
    """Raised when an idempotency key is reused with different cycle inputs."""

    http_status = 409
    error_code = "IDEMPOTENCY_CONFLICT"


class ScheduleApprovalError(SentinelError):
    """Raised when a Guardian ScheduleSign attempt is invalid or unauthorized."""

    http_status = 403
    error_code = "SCHEDULE_APPROVAL_DENIED"


class SimulationOnlyParameterError(SentinelError):
    """Raised when a Dry-Run-only stress parameter is sent on a live cycle."""

    http_status = 400
    error_code = "SIMULATION_ONLY_PARAMETER"


class DailyLlmBudgetExceededError(SentinelError):
    """Raised when the daily live Gemini strategist call ceiling is reached."""

    http_status = 429
    error_code = "DAILY_LLM_BUDGET_EXCEEDED"
