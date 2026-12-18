"""Tests for the autonomous heartbeat driven by ticks scheduled on Hedera."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from sentinel_desk.adapters.hedera.execution import FakeDeFiExecutionAdapter
from sentinel_desk.adapters.hedera.hcs_anchor import FakeHcsAnchorClient
from sentinel_desk.adapters.hedera.heartbeat import (
    FakeHeartbeatScheduler,
    LiveHederaHeartbeatScheduler,
    parse_tick_number,
    tick_memo,
)
from sentinel_desk.adapters.hedera.mirror_node import FakeMirrorNodeClient
from sentinel_desk.adapters.hedera.pool_history import FakePoolHistory
from sentinel_desk.adapters.hedera.receipts import require_success
from sentinel_desk.adapters.hedera.saucerswap import FakeMarketOracle
from sentinel_desk.adapters.x402.blocky402_client import FakeX402SignalClient
from sentinel_desk.adapters.x402.signal_server import MarketSignalEngine
from sentinel_desk.agent.strategist import FakeDeFiStrategist
from sentinel_desk.api.app import create_app
from sentinel_desk.config import SentinelSettings
from sentinel_desk.domain.errors import InfrastructureUnavailableError
from sentinel_desk.domain.models import CycleState, TradeAction
from sentinel_desk.services.heartbeat import HeartbeatService
from sentinel_desk.services.orchestrator import SentinelOrchestrator
from sentinel_desk.storage.sqlite_ledger import SqliteLedgerRepository
from tests.conftest import AGENT_ID, FIXED_NOW

INTERVAL = 900


class _MutableClock:
    def __init__(self, ts: datetime) -> None:
        self.ts = ts

    def now_utc(self) -> datetime:
        return self.ts

    def advance(self, seconds: float) -> None:
        self.ts = self.ts + timedelta(seconds=seconds)


def _make(
    tmp_path: Path,
    *,
    live_pin: str = "",
    strategist_fail: Exception | None = None,
    max_ticks_per_day: int = 48,
) -> tuple[HeartbeatService, FakeHeartbeatScheduler, _MutableClock, SentinelOrchestrator]:
    clock = _MutableClock(FIXED_NOW)
    settings = SentinelSettings(
        hedera_network="mock",
        db_path=str(tmp_path / "heartbeat.sqlite3"),
        demo_live_pin=live_pin,
    )
    orch = SentinelOrchestrator(
        settings=settings,
        clock=clock,
        mirror_node=FakeMirrorNodeClient(),
        market_oracle=FakeMarketOracle(),
        x402_signal=FakeX402SignalClient(),
        signal_engine=MarketSignalEngine(FakePoolHistory()),
        strategist=FakeDeFiStrategist(fail_with=strategist_fail),
        execution=FakeDeFiExecutionAdapter(guardian_account_id=settings.guardian_account_id),
        hcs_anchor=FakeHcsAnchorClient(),
        ledger=SqliteLedgerRepository(settings.db_path),
    )
    scheduler = FakeHeartbeatScheduler(clock=clock)
    service = HeartbeatService(
        orchestrator=orch,
        scheduler=scheduler,
        clock=clock,
        interval_seconds=INTERVAL,
        poll_seconds=0.01,
        max_ticks_per_day=max_ticks_per_day,
    )
    return service, scheduler, clock, orch


async def test_tick_fires_one_autonomous_cycle_and_schedules_the_next(tmp_path: Path) -> None:
    service, scheduler, clock, orch = _make(tmp_path, live_pin="operator-pin")

    await service.poll_once()  # nothing pending yet: schedules tick 1
    first = service.status().pending_tick
    assert first is not None
    assert first.tick_number == 1
    assert first.execute_at == FIXED_NOW + timedelta(seconds=INTERVAL)

    # Before the tick executes on-chain, nothing runs.
    clock.advance(INTERVAL - 1)
    await service.poll_once()
    assert service.status().ticks_fired == 0
    assert orch.ledger.list_cycles() == ()

    clock.advance(1)
    await service.poll_once()
    status = service.status()
    assert status.ticks_fired == 1
    assert status.last_tick == first
    assert status.last_error is None

    # The cycle ran live without an operator PIN, tied to the schedule that triggered it.
    (record,) = orch.ledger.list_cycles()
    assert record.idempotency_key == f"tick-{first.schedule_id}"
    assert record.trigger_schedule_id == first.schedule_id
    assert record.state == CycleState.SETTLED
    assert record.proposal.action == TradeAction.SWAP
    assert status.last_cycle_id == record.cycle_id
    anchored = orch.hcs_anchor.messages[-1]  # type: ignore[attr-defined]
    assert anchored["trigger"] == first.schedule_id

    # And the agent scheduled its own next wake-up.
    second = status.pending_tick
    assert second is not None
    assert second.tick_number == 2
    assert second.execute_at == clock.now_utc() + timedelta(seconds=INTERVAL)


async def test_same_tick_is_never_run_twice(tmp_path: Path) -> None:
    service, _scheduler, clock, orch = _make(tmp_path)
    await service.poll_once()
    tick = service.status().pending_tick
    assert tick is not None
    clock.advance(INTERVAL)
    await service.poll_once()

    replay = await orch.run_cycle(
        idempotency_key=f"tick-{tick.schedule_id}",
        scenario_hint="autonomous",
        trigger_schedule_id=tick.schedule_id,
        internally_authorized=True,
    )
    assert replay.warnings == ("IDEMPOTENT_REPLAY",)
    assert len(orch.ledger.list_cycles()) == 1


async def test_early_execution_halts_instead_of_spinning(tmp_path: Path) -> None:
    service, scheduler, clock, orch = _make(tmp_path)
    await service.poll_once()
    tick = service.status().pending_tick
    assert tick is not None
    # The network executed the tick at once, i.e. it did not honor wait-for-expiry.
    scheduler.forced_executed_at[tick.schedule_id] = clock.now_utc()

    await service.poll_once()
    status = service.status()
    assert status.running is False
    assert status.ticks_fired == 0
    assert status.pending_tick is None
    assert "did not hold it until expiry" in (status.stopped_reason or "")
    assert orch.ledger.list_cycles() == ()


async def test_tick_deleted_on_chain_halts_the_heartbeat(tmp_path: Path) -> None:
    service, scheduler, _clock, orch = _make(tmp_path)
    await service.poll_once()
    tick = service.status().pending_tick
    assert tick is not None
    scheduler.cancelled.add(tick.schedule_id)

    await service.poll_once()
    assert service.status().running is False
    assert "deleted on-chain" in (service.status().stopped_reason or "")
    assert orch.ledger.list_cycles() == ()


async def test_failed_cycles_fail_closed_and_stop_after_the_limit(tmp_path: Path) -> None:
    service, _scheduler, clock, orch = _make(
        tmp_path,
        strategist_fail=InfrastructureUnavailableError("LLM down", dependency="llm_strategist"),
    )
    await service.poll_once()
    for expected_failures in (1, 2, 3):
        clock.advance(INTERVAL)
        await service.poll_once()
        assert service.status().consecutive_failures == expected_failures
        assert "SYSTEM_ERROR" in (service.status().last_error or "")

    status = service.status()
    assert status.running is False
    assert "3 consecutive heartbeat cycles failed" in (status.stopped_reason or "")
    # No funds moved and no further tick was scheduled once it stopped.
    assert orch.ledger.list_cycles() == ()
    assert status.pending_tick is None


async def test_daily_cap_defers_the_next_tick_to_the_next_utc_day(tmp_path: Path) -> None:
    service, _scheduler, clock, _orch = _make(tmp_path, max_ticks_per_day=1)
    await service.poll_once()
    clock.advance(INTERVAL)
    await service.poll_once()

    status = service.status()
    assert status.ticks_fired_today == 1
    assert status.pending_tick is not None
    next_day = (FIXED_NOW + timedelta(days=1)).replace(hour=0, minute=0, second=0)
    assert status.pending_tick.execute_at == next_day + timedelta(seconds=INTERVAL)


async def test_start_adopts_a_pending_tick_and_stop_deletes_it(tmp_path: Path) -> None:
    service, scheduler, clock, _orch = _make(tmp_path)
    existing = await scheduler.schedule_tick(
        tick_number=7,
        execute_at=clock.now_utc() + timedelta(seconds=300),
        now_utc=clock.now_utc(),
    )

    started = await service.start()
    assert started.running is True
    # The tick already on-chain is adopted; no duplicate is scheduled.
    assert started.pending_tick == existing
    assert len(scheduler.ticks) == 1

    stopped = await service.stop()
    assert stopped.running is False
    assert stopped.pending_tick is None
    assert stopped.stopped_reason == "stopped by operator"
    assert existing.schedule_id in scheduler.cancelled


async def test_start_ignores_a_stale_tick_and_schedules_a_fresh_one(tmp_path: Path) -> None:
    service, scheduler, clock, orch = _make(tmp_path)
    stale = await scheduler.schedule_tick(
        tick_number=4,
        execute_at=clock.now_utc() + timedelta(seconds=60),
        now_utc=clock.now_utc(),
    )
    clock.advance(3_600)  # the server was down while that tick executed

    started = await service.start()
    await service.stop(cancel_pending=False)
    assert started.pending_tick is not None
    assert started.pending_tick.schedule_id != stale.schedule_id
    assert started.pending_tick.tick_number == 5
    # The missed tick is never acted on after the fact.
    assert orch.ledger.list_cycles() == ()


async def test_stop_reports_a_tick_that_already_executed_instead_of_claiming_deletion(
    tmp_path: Path,
) -> None:
    service, scheduler, clock, orch = _make(tmp_path)
    await service.poll_once()
    tick = service.status().pending_tick
    assert tick is not None
    # The tick fires on-chain, and the operator stops before the watcher's next poll.
    clock.advance(INTERVAL)

    stopped = await service.stop()
    assert stopped.pending_tick is None
    assert "had already executed on-chain" in (stopped.stopped_reason or "")
    assert tick.schedule_id not in scheduler.cancelled
    assert orch.ledger.list_cycles() == ()


async def test_stop_keeps_the_tick_listed_when_hedera_refuses_the_delete(tmp_path: Path) -> None:
    service, scheduler, _clock, _orch = _make(tmp_path)
    await service.poll_once()
    tick = service.status().pending_tick
    assert tick is not None

    async def refuse(_schedule_id: str) -> None:
        raise InfrastructureUnavailableError(
            "Hedera rejected ScheduleDelete: INVALID_SCHEDULE_ID", dependency="hedera_schedule"
        )

    scheduler.cancel_tick = refuse  # type: ignore[method-assign]
    stopped = await service.stop()
    assert stopped.running is False
    assert stopped.pending_tick == tick
    assert "not deleted" in (stopped.last_error or "")
    assert "INVALID_SCHEDULE_ID" in (stopped.last_error or "")


@pytest.mark.hedera_extra
def test_require_success_raises_on_a_failed_receipt_status() -> None:
    require_success(22, "ScheduleCreate")  # SUCCESS
    with pytest.raises(InfrastructureUnavailableError, match="INVALID_SCHEDULE_ID"):
        require_success(201, "ScheduleDelete for 0.0.1")
    with pytest.raises(InfrastructureUnavailableError, match="ScheduleDelete"):
        require_success(None, "ScheduleDelete for 0.0.1")


def test_tick_memo_round_trips_and_rejects_other_schedules() -> None:
    assert parse_tick_number(tick_memo(42)) == 42
    assert parse_tick_number("SentinelDesk REFER cyc-abc 123") is None
    assert parse_tick_number("SentinelDesk TICK abc") is None


async def test_live_scheduler_reads_tick_state_from_the_mirror_node() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/schedules/0.0.555":
            return httpx.Response(
                200,
                json={"executed_timestamp": "1796400000.250000000", "deleted": False},
            )
        if request.url.path == "/api/v1/schedules/0.0.556":
            return httpx.Response(200, json={"executed_timestamp": None, "deleted": True})
        assert request.url.path == "/api/v1/schedules"
        assert request.url.params["account.id"] == AGENT_ID
        return httpx.Response(
            200,
            json={
                "schedules": [
                    {"schedule_id": "0.0.900", "memo": "SentinelDesk REFER cyc-1 abc"},
                    {
                        "schedule_id": "0.0.556",
                        "memo": "SentinelDesk TICK 9",
                        "expiration_time": "1796400900.000000000",
                        "consensus_timestamp": "1796400000.100000000",
                    },
                ]
            },
        )

    scheduler = LiveHederaHeartbeatScheduler(
        topic_id="0.0.7000003",
        agent_account_id=AGENT_ID,
        agent_private_key="",
        agent_uaid="uaid:test",
        mirror_base_url="https://mirror.invalid",
        transport=httpx.MockTransport(handler),
    )
    executed = await scheduler.fetch_tick_status("0.0.555")
    assert executed.executed_at is not None
    assert executed.executed_at.timestamp() == pytest.approx(1796400000.25)
    assert (await scheduler.fetch_tick_status("0.0.556")).deleted is True

    latest = await scheduler.find_latest_tick()
    assert latest is not None
    assert (latest.tick_number, latest.schedule_id) == (9, "0.0.556")
    assert int(latest.execute_at.timestamp()) == 1796400900


async def test_schedule_not_yet_indexed_by_the_mirror_counts_as_not_executed() -> None:
    scheduler = LiveHederaHeartbeatScheduler(
        topic_id="0.0.7000003",
        agent_account_id=AGENT_ID,
        agent_private_key="",
        agent_uaid="uaid:test",
        mirror_base_url="https://mirror.invalid",
        transport=httpx.MockTransport(lambda _r: httpx.Response(404, json={})),
    )
    status = await scheduler.fetch_tick_status("0.0.555")
    assert status.executed_at is None
    assert status.deleted is False


async def test_watcher_fault_is_reported_then_cleared_by_the_next_clean_poll(
    tmp_path: Path,
) -> None:
    import asyncio

    service, scheduler, _clock, _orch = _make(tmp_path)
    await service.start()
    try:
        scheduler.fail_with = InfrastructureUnavailableError("mirror 503", dependency="mirror_node")
        for _ in range(200):
            if service.status().last_error:
                break
            await asyncio.sleep(0.01)
        assert "mirror 503" in (service.status().last_error or "")
        assert service.status().running is True

        scheduler.fail_with = None
        for _ in range(200):
            if service.status().last_error is None:
                break
            await asyncio.sleep(0.01)
        assert service.status().last_error is None
    finally:
        await service.stop(cancel_pending=False)


async def test_live_scheduler_fails_closed_on_mirror_errors() -> None:
    scheduler = LiveHederaHeartbeatScheduler(
        topic_id="0.0.7000003",
        agent_account_id=AGENT_ID,
        agent_private_key="",
        agent_uaid="uaid:test",
        mirror_base_url="https://mirror.invalid",
        transport=httpx.MockTransport(lambda _r: httpx.Response(503, json={})),
    )
    with pytest.raises(InfrastructureUnavailableError):
        await scheduler.fetch_tick_status("0.0.555")


def test_api_heartbeat_is_pin_gated_and_reports_status(tmp_path: Path) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        db_path=str(tmp_path / "api_heartbeat.sqlite3"),
        demo_live_pin="operator-pin",
        heartbeat_interval_seconds=600,
    )
    with TestClient(create_app(settings=settings)) as client:
        idle = client.get("/api/v1/heartbeat").json()
        assert idle["running"] is False
        assert idle["interval_seconds"] == 600
        assert idle["pending_tick"] is None

        denied = client.post("/api/v1/heartbeat/start", json={"operator_pin": "wrong"})
        assert denied.status_code == 403
        assert client.get("/api/v1/heartbeat").json()["running"] is False

        started = client.post("/api/v1/heartbeat/start", json={"operator_pin": "operator-pin"})
        assert started.status_code == 200
        body = started.json()
        assert body["running"] is True
        assert body["pending_tick"]["tick_number"] == 1
        assert body["pending_tick"]["hashscan_url"].startswith("https://hashscan.io/")

        assert client.post("/api/v1/heartbeat/stop", json={}).status_code == 403
        stopped = client.post("/api/v1/heartbeat/stop", json={"operator_pin": "operator-pin"})
        assert stopped.status_code == 200
        assert stopped.json()["running"] is False
        assert stopped.json()["pending_tick"] is None


async def test_background_loop_fires_ticks_without_any_caller(tmp_path: Path) -> None:
    import asyncio

    service, _scheduler, clock, orch = _make(tmp_path)
    await service.start()
    try:
        clock.advance(INTERVAL)
        for _ in range(200):
            if service.status().ticks_fired >= 1 and service.status().pending_tick is not None:
                break
            await asyncio.sleep(0.01)
        status = service.status()
        assert status.ticks_fired == 1
        assert status.pending_tick is not None
        assert status.pending_tick.tick_number == 2
        assert len(orch.ledger.list_cycles()) == 1
    finally:
        await service.stop()
    assert service.status().running is False


async def test_concurrent_start_calls_schedule_only_one_tick(tmp_path: Path) -> None:
    import asyncio

    service, scheduler, _clock, _orch = _make(tmp_path)
    orig_schedule = scheduler.schedule_tick

    async def slow_schedule(*, tick_number, execute_at, now_utc):
        await asyncio.sleep(0.05)
        return await orig_schedule(tick_number=tick_number, execute_at=execute_at, now_utc=now_utc)

    scheduler.schedule_tick = slow_schedule  # type: ignore[method-assign]
    try:
        s1, s2 = await asyncio.gather(service.start(), service.start())
        assert s1.running is True and s2.running is True
        assert len(scheduler.ticks) == 1
    finally:
        await service.stop()


async def test_armed_heartbeat_uses_operator_llm_reserve_after_public_cap_exhausted(
    tmp_path: Path,
) -> None:
    service, _scheduler, clock, orch = _make(tmp_path)
    orch.settings = orch.settings.model_copy(
        update={
            "llm_mode": "live",
            "demo_live_pin": "op-pin",
            "max_daily_llm_calls": 1,
            "operator_llm_reserve_calls": 2,
        }
    )
    # Public Dry-Run consumes the 1-call public daily cap
    await orch.run_cycle(scenario_hint="approved_dca", dry_run=True)

    # An armed heartbeat tick (internally_authorized=True) draws from the operator reserve
    await service.start()
    try:
        clock.advance(INTERVAL)
        await service.poll_once()
        status = service.status()
        assert status.ticks_fired == 1
        assert status.consecutive_failures == 0
        assert status.last_cycle_id is not None
    finally:
        await service.stop()
