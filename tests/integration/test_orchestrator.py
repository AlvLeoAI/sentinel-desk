"""Integration and fault-injection tests for SentinelOrchestrator."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from sentinel_desk.adapters.hedera.execution import FakeDeFiExecutionAdapter
from sentinel_desk.adapters.hedera.hcs_anchor import FakeHcsAnchorClient
from sentinel_desk.adapters.hedera.mirror_node import FakeMirrorNodeClient
from sentinel_desk.adapters.hedera.pool_history import FakePoolHistory
from sentinel_desk.adapters.hedera.saucerswap import FakeMarketOracle
from sentinel_desk.adapters.x402.blocky402_client import FakeX402SignalClient
from sentinel_desk.adapters.x402.signal_server import MarketSignalEngine
from sentinel_desk.agent.strategist import FakeDeFiStrategist
from sentinel_desk.config import SentinelSettings
from sentinel_desk.domain.errors import (
    InfrastructureUnavailableError,
    ScheduleApprovalError,
    SimulationOnlyParameterError,
)
from sentinel_desk.domain.models import CycleState, ExecutionStatus, MarketRegime, Verdict
from sentinel_desk.services.orchestrator import SentinelOrchestrator
from sentinel_desk.storage.sqlite_ledger import SqliteLedgerRepository
from tests.conftest import FIXED_NOW


class _FrozenClock:
    def __init__(self, ts: datetime) -> None:
        self._ts = ts

    def now_utc(self) -> datetime:
        return self._ts


def _make_orchestrator(
    tmp_path: Path,
    *,
    mirror_fail: Exception | None = None,
    hcs_timeout: bool = False,
    signal_regime: MarketRegime = MarketRegime.NORMAL,
    history_fail: Exception | None = None,
) -> SentinelOrchestrator:
    settings = SentinelSettings(hedera_network="mock", db_path=str(tmp_path / "test.sqlite3"))
    return SentinelOrchestrator(
        settings=settings,
        clock=_FrozenClock(FIXED_NOW),
        mirror_node=FakeMirrorNodeClient(fail_with=mirror_fail),
        market_oracle=FakeMarketOracle(),
        x402_signal=FakeX402SignalClient(regime=signal_regime),
        signal_engine=MarketSignalEngine(FakePoolHistory(fail_with=history_fail)),
        strategist=FakeDeFiStrategist(),
        execution=FakeDeFiExecutionAdapter(guardian_account_id=settings.guardian_account_id),
        hcs_anchor=FakeHcsAnchorClient(simulate_timeout=hcs_timeout),
        ledger=SqliteLedgerRepository(settings.db_path),
    )


async def test_orchestrator_approved_refer_guardian_sign_and_declined(tmp_path: Path) -> None:
    orch = _make_orchestrator(tmp_path)

    # 1. HCS-14 identity manifest
    manifest_res = await orch.publish_agent_identity()
    assert manifest_res.status == "ANCHORED"
    assert manifest_res.sequence_number == 1

    # 2. APPROVED autonomous Smart-DCA swap
    approved = await orch.run_cycle(idempotency_key="demo-approved", scenario_hint="approved_dca")
    assert approved.execution_status == ExecutionStatus.OK
    assert approved.record.decision.verdict == Verdict.APPROVED
    assert approved.record.state == CycleState.SETTLED
    assert approved.record.swap_result is not None
    assert approved.record.hcs_anchor is not None
    assert approved.record.hcs_anchor.sequence_number == 2

    # Idempotent replay returns exact same record without executing a second swap
    replay = await orch.run_cycle(idempotency_key="demo-approved", scenario_hint="approved_dca")
    assert "IDEMPOTENT_REPLAY" in replay.warnings
    assert replay.record.cycle_id == approved.record.cycle_id

    # 3. REFER high-value trade -> ScheduleCreate -> Guardian ScheduleSign -> Swap Executed
    referred = await orch.run_cycle(idempotency_key="demo-refer", scenario_hint="refer_large")
    assert referred.record.decision.verdict == Verdict.REFER
    assert referred.record.state == CycleState.SCHEDULED
    assert referred.record.schedule_result is not None
    sched_id = referred.record.schedule_result.schedule_id

    with pytest.raises(ScheduleApprovalError):
        await orch.guardian_approve_schedule(schedule_id=sched_id, guardian_pin="wrong-pin")

    signed = await orch.guardian_approve_schedule(
        schedule_id=sched_id,
        guardian_pin=orch.settings.demo_guardian_pin,
    )
    assert signed.record.state == CycleState.SCHEDULE_EXECUTED
    assert signed.record.schedule_sign_result is not None
    assert signed.record.swap_result is not None

    # 4. DECLINED slippage breach -> 0 execution, anchored on HCS
    declined = await orch.run_cycle(
        idempotency_key="demo-declined", scenario_hint="decline_slippage"
    )
    assert declined.record.decision.verdict == Verdict.DECLINED
    assert declined.record.state == CycleState.DECLINED
    assert declined.record.swap_result is None
    assert declined.record.schedule_result is None


async def test_high_vol_signal_escalates_small_swap_to_refer(tmp_path: Path) -> None:
    orch = _make_orchestrator(tmp_path, signal_regime=MarketRegime.HIGH_VOL)
    vol_refer = await orch.run_cycle(idempotency_key="demo-highvol", scenario_hint="approved_dca")
    assert vol_refer.record.decision.verdict == Verdict.REFER
    assert vol_refer.record.state == CycleState.SCHEDULED


async def test_live_cycle_rejects_regime_override_before_any_spend(tmp_path: Path) -> None:
    orch = _make_orchestrator(tmp_path)
    with pytest.raises(SimulationOnlyParameterError):
        await orch.run_cycle(
            idempotency_key="live-override",
            scenario_hint="approved_dca",
            regime_override=MarketRegime.HIGH_VOL,
        )
    assert orch.ledger.list_cycles(limit=5) == ()


async def test_dry_run_reports_measured_signal_and_labels_simulated_override(
    tmp_path: Path,
) -> None:
    orch = _make_orchestrator(tmp_path)

    measured = await orch.run_cycle(scenario_hint="approved_dca", dry_run=True)
    sig = measured.record.x402_signal
    assert sig.regime == MarketRegime.NORMAL
    assert sig.regime_simulated is False
    assert sig.sample_count == 7
    assert sig.window_seconds == 86_400
    assert 30 <= sig.volatility_bps < 300

    stressed = await orch.run_cycle(
        scenario_hint="approved_dca",
        dry_run=True,
        regime_override=MarketRegime.HIGH_VOL,
    )
    stress_sig = stressed.record.x402_signal
    assert stress_sig.regime == MarketRegime.HIGH_VOL
    assert stress_sig.regime_simulated is True
    assert stress_sig.summary.startswith("SIMULATED HIGH_VOL")
    # The forced regime never rewrites the measured numbers.
    assert stress_sig.volatility_bps == sig.volatility_bps
    assert stressed.record.decision.verdict == Verdict.REFER


async def test_dry_run_fails_closed_when_pool_history_is_unavailable(tmp_path: Path) -> None:
    orch = _make_orchestrator(
        tmp_path,
        history_fail=InfrastructureUnavailableError("logs down", dependency="mirror_node"),
    )
    with pytest.raises(InfrastructureUnavailableError):
        await orch.run_cycle(scenario_hint="approved_dca", dry_run=True)


async def test_fault_injection_mirror_failure_raises_503_not_declined(tmp_path: Path) -> None:
    orch = _make_orchestrator(
        tmp_path,
        mirror_fail=InfrastructureUnavailableError("Mirror down", dependency="mirror_node"),
    )
    with pytest.raises(InfrastructureUnavailableError):
        await orch.run_cycle(idempotency_key="fail-mirror")


async def test_fault_injection_hcs_timeout_returns_degraded_and_enqueues_outbox(
    tmp_path: Path,
) -> None:
    orch = _make_orchestrator(tmp_path, hcs_timeout=True)
    res = await orch.run_cycle(idempotency_key="degraded-hcs", scenario_hint="approved_dca")
    assert res.execution_status == ExecutionStatus.DEGRADED
    assert "HCS_ANCHOR_PENDING_RETRY" in res.warnings
    assert orch.ledger.pending_hcs_count() == 1


async def test_strategist_dissent_escalates_small_order_to_guardian_and_is_anchored(
    tmp_path: Path,
) -> None:
    orch = _make_orchestrator(tmp_path)
    res = await orch.run_cycle(idempotency_key="dissent-1", scenario_hint="dissent_order")

    assert res.record.proposal.strategist_dissent is True
    # 2 HBAR is inside the Tier-1 cap; only the dissent sends it to the Guardian.
    assert res.record.proposal.amount_in_base_units == 200_000_000
    assert res.record.decision.verdict == Verdict.REFER
    assert res.record.state == CycleState.SCHEDULED
    assert res.record.swap_result is None
    assert res.record.schedule_result is not None
    anchored = orch.hcs_anchor.messages[-1]  # type: ignore[attr-defined]
    assert anchored["cycle_id"] == res.record.cycle_id
    assert anchored["dissent"] is True


async def test_autonomous_cycle_runs_without_an_operator_order(tmp_path: Path) -> None:
    orch = _make_orchestrator(tmp_path)
    res = await orch.run_cycle(idempotency_key="auto-1", scenario_hint="autonomous")
    assert res.record.proposal.strategist_dissent is False
    assert res.record.decision.verdict == Verdict.APPROVED
    assert res.record.state == CycleState.SETTLED
