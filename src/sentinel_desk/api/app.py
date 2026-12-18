"""FastAPI application factory, dependency wiring, and unified error mapping."""

from __future__ import annotations

import hmac
import logging
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Annotated, Any

import httpx
from fastapi import Body, FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from sentinel_desk import __version__
from sentinel_desk.adapters.hedera.execution import FakeDeFiExecutionAdapter
from sentinel_desk.adapters.hedera.hcs_anchor import FakeHcsAnchorClient
from sentinel_desk.adapters.hedera.heartbeat import FakeHeartbeatScheduler
from sentinel_desk.adapters.hedera.mirror_node import FakeMirrorNodeClient
from sentinel_desk.adapters.hedera.pool_history import FakePoolHistory
from sentinel_desk.adapters.hedera.saucerswap import FakeMarketOracle
from sentinel_desk.adapters.x402.blocky402_client import Blocky402SignalClient
from sentinel_desk.adapters.x402.signal_server import (
    MarketSignalEngine,
    create_x402_signal_router,
)
from sentinel_desk.agent.strategist import FakeDeFiStrategist, GoogleAdkDeFiStrategist
from sentinel_desk.api.schemas import (
    ErrorResponseDTO,
    GuardianSignRequestDTO,
    HeartbeatControlRequestDTO,
    PublishIdentityRequestDTO,
    RunCycleRequestDTO,
)
from sentinel_desk.config import (
    SentinelSettings,
    SystemClock,
    build_default_mandate,
    validate_startup_invariants,
)
from sentinel_desk.domain.errors import ScheduleApprovalError, SentinelError
from sentinel_desk.domain.models import ExecutionStatus, sha256_digest
from sentinel_desk.domain.ports import HeartbeatSchedulerPort
from sentinel_desk.services.heartbeat import HeartbeatService
from sentinel_desk.services.orchestrator import SentinelOrchestrator
from sentinel_desk.storage.sqlite_ledger import SqliteLedgerRepository

logger = logging.getLogger(__name__)


def _build_heartbeat(settings: SentinelSettings, orch: SentinelOrchestrator) -> HeartbeatService:
    scheduler: HeartbeatSchedulerPort
    if settings.hedera_network == "testnet":
        from sentinel_desk.adapters.hedera.heartbeat import LiveHederaHeartbeatScheduler

        scheduler = LiveHederaHeartbeatScheduler(
            topic_id=settings.hcs_audit_topic_id,
            agent_account_id=settings.agent_account_id,
            agent_private_key=settings.agent_private_key,
            agent_uaid=settings.agent_uaid(),
            mirror_base_url=settings.mirror_node_url,
        )
    else:
        scheduler = FakeHeartbeatScheduler(clock=orch.clock)
    return HeartbeatService(
        orchestrator=orch,
        scheduler=scheduler,
        clock=orch.clock,
        interval_seconds=settings.heartbeat_interval_seconds,
        poll_seconds=settings.heartbeat_poll_seconds,
        max_ticks_per_day=settings.heartbeat_max_ticks_per_day,
        max_consecutive_failures=settings.heartbeat_max_consecutive_failures,
    )


def _build_default_orchestrator(
    settings: SentinelSettings,
    app: FastAPI,
) -> SentinelOrchestrator:
    clock = SystemClock()
    ledger = SqliteLedgerRepository(settings.db_path)

    if settings.hedera_network == "testnet":
        from sentinel_desk.adapters.hedera.execution import LiveHederaDeFiExecutionAdapter
        from sentinel_desk.adapters.hedera.hcs_anchor import LiveTestnetHcsAnchorClient
        from sentinel_desk.adapters.hedera.mirror_node import LiveMirrorNodeClient
        from sentinel_desk.adapters.hedera.pool_history import LiveMirrorPoolHistory
        from sentinel_desk.adapters.hedera.saucerswap import LiveSaucerSwapOracle

        mirror_node: Any = LiveMirrorNodeClient(
            settings.mirror_node_url,
            max_lag_seconds=settings.mirror_node_max_lag_seconds,
        )
        market_oracle: Any = LiveSaucerSwapOracle(settings.saucerswap_api_url)
        pool_history: Any = LiveMirrorPoolHistory(settings.mirror_node_url)
        execution: Any = LiveHederaDeFiExecutionAdapter(
            network=settings.hedera_network,
            rpc_url=settings.hashio_rpc_url,
            agent_account_id=settings.agent_account_id,
            agent_private_key=settings.agent_private_key,
            guardian_account_id=settings.guardian_account_id,
            guardian_private_key=settings.guardian_private_key,
        )
        hcs_anchor: Any = LiveTestnetHcsAnchorClient(
            network=settings.hedera_network,
            topic_id=settings.hcs_audit_topic_id,
            operator_account_id=settings.agent_account_id,
            operator_private_key=settings.agent_private_key,
        )
    else:
        mirror_node = FakeMirrorNodeClient()
        market_oracle = FakeMarketOracle()
        pool_history = FakePoolHistory()
        execution = FakeDeFiExecutionAdapter(guardian_account_id=settings.guardian_account_id)
        hcs_anchor = FakeHcsAnchorClient(topic_id=settings.hcs_audit_topic_id)

    # Use in-process ASGI transport when targeting our co-hosted /x402/signal endpoint
    # to avoid self-HTTP deadlocks on single-worker Cloud Run / Railway containers.
    use_asgi = settings.signal_oracle_url.startswith(
        ("http://127.0.0.1", "http://localhost", "http://testserver")
    )
    x402_signal = Blocky402SignalClient(
        signal_url=settings.signal_oracle_url,
        facilitator_url=settings.blocky402_facilitator_url,
        network=settings.hedera_network,
        agent_account_id=settings.agent_account_id,
        agent_private_key=settings.agent_private_key,
        transport=httpx.ASGITransport(app=app) if use_asgi else None,
    )

    strategist: Any = (
        GoogleAdkDeFiStrategist(
            model=settings.gemini_model,
            timeout_seconds=settings.llm_timeout_seconds,
        )
        if settings.llm_mode == "live"
        else FakeDeFiStrategist()
    )

    return SentinelOrchestrator(
        settings=settings,
        clock=clock,
        mirror_node=mirror_node,
        market_oracle=market_oracle,
        x402_signal=x402_signal,
        signal_engine=MarketSignalEngine(
            pool_history,
            window_seconds=settings.signal_window_seconds,
        ),
        strategist=strategist,
        execution=execution,
        hcs_anchor=hcs_anchor,
        ledger=ledger,
    )


def create_app(
    *,
    settings: SentinelSettings | None = None,
    orchestrator: SentinelOrchestrator | None = None,
) -> FastAPI:
    cfg = settings or SentinelSettings()
    validate_startup_invariants(cfg)

    @asynccontextmanager
    async def lifespan(running_app: FastAPI) -> AsyncIterator[None]:
        heartbeat_svc: HeartbeatService = running_app.state.heartbeat
        if cfg.heartbeat_enabled:
            try:
                await heartbeat_svc.start()
            except SentinelError as exc:
                logger.warning("Heartbeat did not start at boot: %s", exc.message)
        yield
        # Leave the tick pending on Hedera so the next boot adopts it instead of losing the beat.
        await heartbeat_svc.stop(reason="server shutdown", cancel_pending=False)

    app = FastAPI(
        title="SentinelDesk API",
        version=__version__,
        lifespan=lifespan,
        description=(
            "AI execution governance prototype with decoupled LLM reasoning, "
            "deterministic R1-R7 authorization guardrails, two-key HITL approvals, "
            "pre-execution revalidation, and tamper-evident audit trails."
        ),
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origins_list(),
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

    orch = orchestrator or _build_default_orchestrator(cfg, app)

    # The paid endpoint and Dry-Run share one engine, so both report the same measured signal.
    x402_net = "hedera:testnet" if cfg.hedera_network == "testnet" else "mock:local"
    app.include_router(
        create_x402_signal_router(
            network=x402_net,
            price_tinybars=cfg.signal_price_tinybars,
            pay_to_account_id=cfg.signal_recipient_account_id,
            facilitator_url=cfg.blocky402_facilitator_url,
            engine=orch.signal_engine,
            now_provider=orch.clock.now_utc,
        )
    )
    cycle_timestamps: deque[float] = deque()
    guardian_timestamps: deque[float] = deque()
    heartbeat = _build_heartbeat(cfg, orch)
    app.state.settings = cfg
    app.state.orchestrator = orch
    app.state.heartbeat = heartbeat

    def _require_heartbeat_operator(pin: str | None) -> None:
        # A heartbeat spends real Testnet funds with no click per cycle, so it is never open.
        if cfg.hedera_network == "testnet" and not cfg.demo_live_pin:
            raise ScheduleApprovalError(
                "Set SENTINEL_DEMO_LIVE_PIN before arming the autonomous heartbeat on Testnet."
            )
        if cfg.demo_live_pin and not hmac.compare_digest(pin or "", cfg.demo_live_pin):
            raise ScheduleApprovalError(
                "Operator PIN required to control the autonomous heartbeat."
            )

    def _check_rate_limit(bucket: deque[float], max_per_min: int) -> JSONResponse | None:
        now_ts = orch.clock.now_utc().timestamp()
        while bucket and (now_ts - bucket[0]) > 60.0:
            bucket.popleft()
        if len(bucket) >= max_per_min:
            err = ErrorResponseDTO(
                error_code="RATE_LIMIT_EXCEEDED",
                message=(
                    f"Public demo rate limit reached ({max_per_min} requests/min). "
                    "Wait briefly before retrying."
                ),
            )
            return JSONResponse(status_code=429, content=err.model_dump(mode="json"))
        bucket.append(now_ts)
        return None

    @app.exception_handler(SentinelError)
    async def handle_sentinel_error(_request: Request, exc: SentinelError) -> JSONResponse:
        dto = ErrorResponseDTO(
            execution_status=ExecutionStatus.ERROR,
            error_code=exc.error_code,
            message=exc.message,
            dependency=exc.dependency,
        )
        return JSONResponse(status_code=exc.http_status, content=dto.model_dump(mode="json"))

    @app.get("/health/live")
    async def health_live() -> dict[str, str]:
        return {"status": "ok", "service": "sentinel-desk", "version": __version__}

    @app.get("/health/ready")
    async def health_ready() -> dict[str, object]:
        db_ok = orch.ledger.health_check()
        utc_day = orch.clock.now_utc().strftime("%Y-%m-%d")
        return {
            "status": "ready" if db_ok else "degraded",
            "db_ok": db_ok,
            "hedera_network": cfg.hedera_network,
            "llm_mode": cfg.llm_mode,
            "agent_account_id": cfg.agent_account_id,
            "guardian_account_id": cfg.guardian_account_id,
            "agent_uaid": cfg.agent_uaid(),
            "hcs_audit_topic_id": cfg.hcs_audit_topic_id,
            "pending_hcs_outbox": orch.ledger.pending_hcs_count(),
            "daily_llm_calls_used": orch.ledger.get_daily_llm_usage(utc_day),
            "daily_llm_calls_limit": cfg.max_daily_llm_calls,
        }

    @app.get("/api/v1/mandate")
    async def get_mandate() -> dict[str, object]:
        now = orch.clock.now_utc()
        mandate = build_default_mandate(cfg, now)
        pair = mandate.allowed_pairs[0]
        return {
            "agent_uaid": cfg.agent_uaid(),
            "mandate_hash": sha256_digest(mandate),
            "hedera_network": cfg.hedera_network,
            "llm_mode": cfg.llm_mode,
            "live_pin_required": bool(cfg.demo_live_pin),
            "signal_vendor_account_id": cfg.signal_recipient_account_id,
            "hcs_topic_url": f"https://hashscan.io/testnet/topic/{cfg.hcs_audit_topic_id}",
            "agent_hashscan_url": f"https://hashscan.io/testnet/account/{cfg.agent_account_id}",
            "guardian_hashscan_url": (
                f"https://hashscan.io/testnet/account/{cfg.guardian_account_id}"
            ),
            "signal_vendor_hashscan_url": (
                f"https://hashscan.io/testnet/account/{cfg.signal_recipient_account_id}"
            ),
            "router_hashscan_url": f"https://hashscan.io/testnet/contract/{pair.router_id}",
            "pool_hashscan_url": f"https://hashscan.io/testnet/contract/{pair.pool_id}",
            "whbar_hashscan_url": f"https://hashscan.io/testnet/token/{pair.token_in}",
            "sauce_hashscan_url": f"https://hashscan.io/testnet/token/{pair.token_out}",
            "mandate": mandate.model_dump(mode="json"),
        }

    @app.post("/api/v1/identity/publish")
    async def publish_identity(
        body: Annotated[PublishIdentityRequestDTO | None, Body()] = None,
    ) -> JSONResponse:
        limited = _check_rate_limit(guardian_timestamps, cfg.max_cycles_per_minute)
        if limited is not None:
            return limited
        pin = body.operator_pin if body else None
        res = await orch.publish_agent_identity(operator_pin=pin)
        return JSONResponse(
            status_code=200,
            content={"agent_uaid": cfg.agent_uaid(), "hcs_anchor": res.model_dump(mode="json")},
        )

    @app.get("/api/v1/telemetry/live")
    async def get_live_telemetry(
        hcs_limit: int = Query(default=10, ge=1, le=25),
    ) -> dict[str, object]:
        now = orch.clock.now_utc()
        mandate = build_default_mandate(cfg, now)
        pair = mandate.allowed_pairs[0]
        agent_snap = await orch.mirror_node.fetch_account_snapshot(
            cfg.agent_account_id,
            expected_tokens=(pair.token_in, pair.token_out),
            now_utc=now,
        )
        guardian_snap = await orch.mirror_node.fetch_account_snapshot(
            cfg.guardian_account_id,
            expected_tokens=(pair.token_in, pair.token_out),
            now_utc=now,
        )
        pool_snap = await orch.market_oracle.fetch_pool_snapshot(
            pair.pool_id,
            pair.router_id,
            pair.token_in,
            pair.token_out,
            now,
        )
        hcs_messages: list[dict[str, Any]] = []
        if hasattr(orch.mirror_node, "fetch_topic_messages"):
            hcs_messages = await orch.mirror_node.fetch_topic_messages(
                cfg.hcs_audit_topic_id,
                limit=hcs_limit,
            )
        return {
            "observed_at": now.isoformat(),
            "agent_balances": {
                "account_id": agent_snap.account_id,
                "hbar_tinybars": agent_snap.hbar_tinybars,
                "sauce_base_units": agent_snap.token_balances.get(pair.token_out, 0),
                "sauce_associated": pair.token_out in agent_snap.associated_tokens,
            },
            "guardian_balances": {
                "account_id": guardian_snap.account_id,
                "hbar_tinybars": guardian_snap.hbar_tinybars,
            },
            "pool": pool_snap.model_dump(mode="json"),
            "hcs_topic_id": cfg.hcs_audit_topic_id,
            "hcs_messages": hcs_messages,
        }

    @app.post("/api/v1/cycles/run")
    async def run_cycle(body: RunCycleRequestDTO) -> JSONResponse:
        limited = _check_rate_limit(cycle_timestamps, cfg.max_cycles_per_minute)
        if limited is not None:
            return limited

        envelope = await orch.run_cycle(
            idempotency_key=body.idempotency_key,
            scenario_hint=body.scenario_hint,
            regime_override=body.regime_override,
            simulate_prior_structuring=body.simulate_prior_structuring,
            dry_run=body.dry_run,
            operator_pin=body.operator_pin,
        )
        return JSONResponse(status_code=200, content=envelope.model_dump(mode="json"))

    @app.post("/api/v1/schedules/{schedule_id}/sign")
    async def sign_schedule(schedule_id: str, body: GuardianSignRequestDTO) -> JSONResponse:
        limited = _check_rate_limit(guardian_timestamps, cfg.max_cycles_per_minute)
        if limited is not None:
            return limited

        envelope = await orch.guardian_approve_schedule(
            schedule_id=schedule_id,
            guardian_pin=body.guardian_pin,
        )
        return JSONResponse(status_code=200, content=envelope.model_dump(mode="json"))

    @app.get("/api/v1/heartbeat")
    async def heartbeat_status() -> JSONResponse:
        return JSONResponse(status_code=200, content=heartbeat.status().model_dump(mode="json"))

    @app.post("/api/v1/heartbeat/start")
    async def heartbeat_start(body: HeartbeatControlRequestDTO) -> JSONResponse:
        limited = _check_rate_limit(guardian_timestamps, cfg.max_cycles_per_minute)
        if limited is not None:
            return limited
        _require_heartbeat_operator(body.operator_pin)
        status = await heartbeat.start()
        return JSONResponse(status_code=200, content=status.model_dump(mode="json"))

    @app.post("/api/v1/heartbeat/stop")
    async def heartbeat_stop(body: HeartbeatControlRequestDTO) -> JSONResponse:
        limited = _check_rate_limit(guardian_timestamps, cfg.max_cycles_per_minute)
        if limited is not None:
            return limited
        _require_heartbeat_operator(body.operator_pin)
        status = await heartbeat.stop()
        return JSONResponse(status_code=200, content=status.model_dump(mode="json"))

    @app.get("/api/v1/cycles")
    async def list_cycles(limit: int = Query(default=25, ge=1, le=100)) -> dict[str, object]:
        now = orch.clock.now_utc()
        mandate = build_default_mandate(cfg, now)
        pair = mandate.allowed_pairs[0]
        local_records = orch.ledger.list_cycles(limit=limit)
        local_ids = {r.cycle_id for r in local_records}
        hcs_hydrated = [
            rec
            for rec in await orch.fetch_hydrated_hcs_records(limit=limit)
            if rec["cycle_id"] not in local_ids
        ]
        window_start = now - timedelta(seconds=mandate.rolling_window_seconds)
        merged_swaps = await orch.list_merged_recent_swaps(
            token_in=pair.token_in,
            since_utc=window_start,
        )
        rolling_spend = sum(s.amount_in_base_units for s in merged_swaps)
        return {
            "count": len(local_records) + len(hcs_hydrated),
            "local_count": len(local_records),
            "hcs_hydrated_count": len(hcs_hydrated),
            "rolling_24h_spend_tinybars": rolling_spend,
            "cycles": [r.model_dump(mode="json") for r in local_records],
            "hcs_hydrated_cycles": hcs_hydrated,
        }

    @app.get("/api/v1/cycles/{cycle_id}")
    async def get_cycle(cycle_id: str) -> JSONResponse:
        rec = orch.ledger.get_cycle(cycle_id)
        if rec is None:
            return JSONResponse(
                status_code=404,
                content=ErrorResponseDTO(
                    error_code="CYCLE_NOT_FOUND",
                    message=f"Cycle '{cycle_id}' not found.",
                ).model_dump(mode="json"),
            )
        return JSONResponse(status_code=200, content=rec.model_dump(mode="json"))

    return app
