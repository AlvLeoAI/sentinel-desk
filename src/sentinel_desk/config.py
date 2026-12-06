"""Typed runtime configuration, default mandate factory, and fail-fast boot guards."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from sentinel_desk.domain.errors import NetworkGuardError
from sentinel_desk.domain.models import AllowedPair, TradeMandate

# Pinned immutable UTC window so mandate_hash is identical across HCS-14 & every cycle.
DEFAULT_MANDATE_VALID_FROM = "2026-12-03T00:00:00+00:00"
DEFAULT_MANDATE_VALID_UNTIL = "2027-01-03T00:00:00+00:00"


class SystemClock:
    """Live UTC wall clock implementing ClockPort."""

    def now_utc(self) -> datetime:
        return datetime.now(UTC)


class SentinelSettings(BaseSettings):
    """Application settings loaded from SENTINEL_* environment variables."""

    model_config = SettingsConfigDict(
        env_prefix="SENTINEL_",
        env_file=None,  # Explicit opt-in only; tests never auto-read developer .env files
        extra="ignore",
    )

    hedera_network: str = "mock"  # "mock" | "testnet"; "mainnet" is hard-blocked at boot
    llm_mode: Literal["fake", "live"] = "fake"

    # ECDSA two-key split (Testnet)
    agent_account_id: str = "0.0.7000001"
    agent_private_key: str = ""
    guardian_account_id: str = "0.0.7000002"
    guardian_private_key: str = ""

    # Hedera Testnet infrastructure
    mirror_node_url: str = "https://testnet.mirrornode.hedera.com"
    mirror_node_max_lag_seconds: int = Field(default=30, ge=5, le=300)
    hashio_rpc_url: str = "https://testnet.hashio.io/api"
    hcs_audit_topic_id: str = "0.0.7000003"

    # SaucerSwap V1 Testnet defaults (WHBAR / SAUCE Pool 0.0.2656382)
    saucerswap_api_url: str = "https://test-api.saucerswap.finance"
    saucerswap_router_id: str = "0.0.19264"
    saucerswap_pool_id: str = "0.0.2656382"
    whbar_token_id: str = "0.0.15058"
    sauce_token_id: str = "0.0.1183558"

    # x402 Paid Signal Oracle via Blocky402 Testnet
    blocky402_facilitator_url: str = "https://api.testnet.blocky402.com"
    signal_oracle_url: str = "http://127.0.0.1:8000/x402/signal"
    signal_recipient_account_id: str = "0.0.7000002"
    signal_price_tinybars: int = Field(default=1_000_000, ge=1)  # 0.01 HBAR
    # Lookback for measured pool volatility (Mirror Node log ranges must stay under 7 days)
    signal_window_seconds: int = Field(default=86_400, ge=3_600, le=518_400)

    # Google ADK / Gemini: Gemini 4 Neon primary (paid tier only), 3.6 Flash fallback
    gemini_model: str = "gemini-4-neon"
    # Per-model strategist deadline. Neon at LOW thinking measured 11-16 s per call on Testnet
    # telemetry, so 30 s leaves headroom; primary + fallback still fit the cockpit's 70 s limit.
    llm_timeout_seconds: float = Field(default=30.0, ge=1.0, le=60.0)

    # Persistence & demo controls
    db_path: str = "./data/sentinel_desk.sqlite3"
    demo_guardian_pin: str = "sentinel-demo"
    demo_live_pin: str = ""  # Optional PIN gating live on-chain cycles; dry-run stays open
    max_cycles_per_minute: int = Field(default=6, ge=1, le=120)
    max_daily_llm_calls: int = Field(default=150, ge=0, le=10_000)  # 0 = unlimited
    operator_llm_reserve_calls: int = Field(default=50, ge=0, le=1_000)
    cors_allow_origins: str = "http://localhost:8501,http://127.0.0.1:8501"

    # Autonomous heartbeat: live cycles triggered by ticks scheduled on Hedera (opt-in)
    heartbeat_enabled: bool = False  # True starts the heartbeat at boot; else use the API
    heartbeat_interval_seconds: int = Field(default=900, ge=60, le=86_400)
    heartbeat_poll_seconds: float = Field(default=5.0, ge=1.0, le=120.0)
    heartbeat_max_ticks_per_day: int = Field(default=48, ge=1, le=288)
    heartbeat_max_consecutive_failures: int = Field(default=3, ge=1, le=20)

    # Default mandate parameters (exact integer tinybars & bps; pinned window for stable hash)
    mandate_valid_from: str = DEFAULT_MANDATE_VALID_FROM
    mandate_valid_until: str = DEFAULT_MANDATE_VALID_UNTIL
    mandate_revoked: bool = False
    auto_approve_limit_tinybars: int = Field(default=500_000_000, gt=0)  # 5 HBAR
    hard_per_trade_limit_tinybars: int = Field(default=2_500_000_000, gt=0)  # 25 HBAR
    rolling_window_limit_tinybars: int = Field(default=5_000_000_000, gt=0)  # 50 HBAR
    rolling_window_seconds: int = Field(default=86_400, ge=60)
    max_slippage_bps: int = Field(default=150, ge=1, le=10_000)
    max_price_impact_bps: int = Field(default=200, ge=1, le=10_000)

    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.cors_allow_origins.split(",") if o.strip()]

    def agent_uaid(self) -> str:
        net = "hedera:testnet" if self.hedera_network == "testnet" else "mock:local"
        return (
            f"uaid:aid:sentinel-desk;uid={self.agent_account_id};"
            f"proto=hedera;nativeId={net}:{self.agent_account_id}"
        )


_PLACEHOLDER_ENTITY_IDS = frozenset(
    {
        "0.0.0000000",
        "0.0.0000001",
        "0.0.0000002",
        "0.0.7000001",
        "0.0.7000002",
        "0.0.7000003",
    }
)


def validate_startup_invariants(settings: SentinelSettings) -> None:
    """Fail-fast boot guard rejecting unsafe networks or missing live credentials."""
    network = settings.hedera_network.strip().lower()
    if network == "mainnet":
        raise NetworkGuardError("HEDERA_NETWORK=mainnet is strictly blocked in SentinelDesk v0.1.")
    if network not in ("mock", "testnet"):
        raise NetworkGuardError(
            f"Unsupported SENTINEL_HEDERA_NETWORK='{settings.hedera_network}'; "
            "expected 'mock' or 'testnet'."
        )
    if network == "testnet":
        if not settings.agent_private_key.strip():
            raise NetworkGuardError(
                "SENTINEL_AGENT_PRIVATE_KEY is required when SENTINEL_HEDERA_NETWORK=testnet."
            )
        for field_name, val in (
            ("SENTINEL_AGENT_ACCOUNT_ID", settings.agent_account_id),
            ("SENTINEL_GUARDIAN_ACCOUNT_ID", settings.guardian_account_id),
            ("SENTINEL_HCS_AUDIT_TOPIC_ID", settings.hcs_audit_topic_id),
            ("SENTINEL_SIGNAL_RECIPIENT_ACCOUNT_ID", settings.signal_recipient_account_id),
        ):
            if val.strip() in _PLACEHOLDER_ENTITY_IDS:
                raise NetworkGuardError(
                    f"{field_name}='{val}' is a placeholder ID; configure a real Testnet ID."
                )


def build_default_mandate(
    settings: SentinelSettings,
    now_utc: datetime | None = None,
) -> TradeMandate:
    """Construct the active WHBAR -> SAUCE mandate with deterministic pinned validity window."""
    _ = now_utc
    whbar_sauce = AllowedPair(
        token_in=settings.whbar_token_id,
        token_out=settings.sauce_token_id,
        router_id=settings.saucerswap_router_id,
        pool_id=settings.saucerswap_pool_id,
        token_in_symbol="WHBAR",
        token_out_symbol="SAUCE",
        token_in_decimals=8,
        token_out_decimals=6,
    )
    return TradeMandate(
        mandate_id="mandate-whbar-sauce-v1",
        agent_account_id=settings.agent_account_id,
        guardian_account_id=settings.guardian_account_id,
        allowed_pairs=(whbar_sauce,),
        auto_approve_limit_base_units=settings.auto_approve_limit_tinybars,
        hard_per_trade_limit_base_units=settings.hard_per_trade_limit_tinybars,
        rolling_window_limit_base_units=settings.rolling_window_limit_tinybars,
        rolling_window_seconds=settings.rolling_window_seconds,
        max_slippage_bps=settings.max_slippage_bps,
        max_price_impact_bps=settings.max_price_impact_bps,
        valid_from=datetime.fromisoformat(settings.mandate_valid_from),
        valid_until=datetime.fromisoformat(settings.mandate_valid_until),
        revoked=settings.mandate_revoked,
    )
