"""Integration and fault-injection tests for SentinelOrchestrator."""

from __future__ import annotations

from datetime import datetime, timedelta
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
from sentinel_desk.domain.models import (
    CycleState,
    ExecutionStatus,
    MarketRegime,
    RuleId,
    Verdict,
)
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


def _audit_message(seq: int, at: datetime, *, cycle_id: str, hbar: float) -> dict[str, object]:
    return {
        "sequence_number": seq,
        "consensus_timestamp": f"{int(at.timestamp())}.000000000",
        "payload": {
            "p": "sentinel-desk-audit-v1",
            "cycle_id": cycle_id,
            "verdict": "APPROVED",
            "state": "SETTLED",
            "amount_in": int(hbar * 100_000_000),
            "rules": [],
        },
    }


def _tick_message(seq: int, at: datetime) -> dict[str, object]:
    return {
        "sequence_number": seq,
        "consensus_timestamp": f"{int(at.timestamp())}.000000000",
        "payload": {"p": "sentinel-desk-tick-v1", "tick": seq},
    }


async def test_cold_start_spend_window_counts_swaps_buried_under_many_messages(
    tmp_path: Path,
) -> None:
    """After a restart the ledger is empty, so the 24h spend comes from the audit topic.

    Nine 5 HBAR swaps sit beneath 60 heartbeat tick messages. A reader capped at the last 25
    messages would see none of them and let the window limit be exceeded.
    """
    orch = _make_orchestrator(tmp_path)
    first_swap_at = FIXED_NOW - timedelta(hours=20)
    swaps = [
        _audit_message(i + 1, first_swap_at + timedelta(minutes=i), cycle_id=f"old-{i}", hbar=5)
        for i in range(9)
    ]
    ticks = [_tick_message(100 + i, FIXED_NOW - timedelta(minutes=120 - i)) for i in range(60)]
    newest_first = list(reversed(swaps + ticks))

    async def history_since(_topic: str, *, since_utc: datetime, max_pages: int = 20):
        _ = max_pages
        return [
            m for m in newest_first if float(str(m["consensus_timestamp"])) >= since_utc.timestamp()
        ]

    orch.mirror_node.fetch_topic_messages_since = history_since  # type: ignore[attr-defined]

    recent = await orch.list_merged_recent_swaps(
        token_in="0.0.15058", since_utc=FIXED_NOW - timedelta(hours=24)
    )
    assert sum(s.amount_in_base_units for s in recent) == 4_500_000_000  # 45 of 50 HBAR

    # 45 HBAR already spent: a 10 HBAR trade would reach 55 and must be declined by R5.
    blocked = await orch.run_cycle(idempotency_key="after-restart", scenario_hint="refer_large")
    assert blocked.record.decision.verdict == Verdict.DECLINED
    assert RuleId.R5_ROLLING_WINDOW_CAP in [f.rule_id for f in blocked.record.decision.findings]
    assert blocked.record.swap_result is None
    assert blocked.record.schedule_result is None


async def test_cycle_fails_closed_when_spend_history_cannot_be_read(tmp_path: Path) -> None:
    orch = _make_orchestrator(tmp_path)

    async def broken_history(_topic: str, *, since_utc: datetime, max_pages: int = 20):
        _ = (since_utc, max_pages)
        raise InfrastructureUnavailableError("topic history down", dependency="mirror_node")

    orch.mirror_node.fetch_topic_messages_since = broken_history  # type: ignore[attr-defined]
    with pytest.raises(InfrastructureUnavailableError, match="topic history down"):
        await orch.run_cycle(idempotency_key="no-history", scenario_hint="approved_dca")
    # Limits could not be evaluated, so nothing was reserved or spent.
    assert orch.ledger.list_cycles() == ()


async def test_orphan_guardian_execution_inside_window_still_counts_toward_r5(
    tmp_path: Path,
) -> None:
    """A REFER created >24h ago whose Guardian execution landed inside the 24h window counts."""
    orch = _make_orchestrator(tmp_path)
    executed_at = FIXED_NOW - timedelta(hours=2)
    orphan_exec = {
        "sequence_number": 99,
        "consensus_timestamp": f"{int(executed_at.timestamp())}.000000000",
        "payload": {
            "p": "sentinel-desk-audit-v1",
            "cycle_id": "cyc-old-refer-new-exec",
            "event": "GUARDIAN_SCHEDULE_EXECUTED",
            "verdict": "REFER",
            "amount_in": 4_500_000_000,  # 45 HBAR executed inside 24h window
            "mandate_hash": "f1afe5d587ab4889",
            "schedule_id": "0.0.11729605",
            "guardian_sign_tx": "0.0.11718200@1796384216.129728794",
            "swap_tx": "0x" + "ab" * 32,
            "state": "SCHEDULE_EXECUTED",
        },
    }

    async def history_since(_topic: str, *, since_utc: datetime, max_pages: int = 20):
        _ = (since_utc, max_pages)
        return [orphan_exec]

    orch.mirror_node.fetch_topic_messages_since = history_since  # type: ignore[attr-defined]
    recent = await orch.list_merged_recent_swaps(
        token_in="0.0.15058", since_utc=FIXED_NOW - timedelta(hours=24)
    )
    assert len(recent) == 1
    assert recent[0].amount_in_base_units == 4_500_000_000

    # With 45 HBAR already executed in-window, a 10 HBAR trade must hit R5 DECLINED
    blocked = await orch.run_cycle(idempotency_key="orphan-r5-check", scenario_hint="refer_large")
    assert blocked.record.decision.verdict == Verdict.DECLINED
    assert RuleId.R5_ROLLING_WINDOW_CAP in [f.rule_id for f in blocked.record.decision.findings]


async def test_dry_run_simulate_prior_structuring_triggers_r6_without_persisting(
    tmp_path: Path,
) -> None:
    orch = _make_orchestrator(tmp_path)
    env = await orch.run_cycle(
        idempotency_key="dry-sim-r6",
        scenario_hint="structuring_probe",
        simulate_prior_structuring=True,
        dry_run=True,
    )
    assert env.record.decision.verdict == Verdict.DECLINED
    assert env.record.decision.primary_rule == RuleId.R6_POSSIBLE_STRUCTURING
    assert "DRY_RUN_NO_ONCHAIN_SPEND" in env.warnings
    assert "SIMULATED_PRIOR_SWAPS_FOR_R6" in env.warnings
    assert orch.ledger.list_cycles(limit=10) == ()


async def test_cosign_revalidates_r3_blocks_when_pool_shifts_below_min_out(
    tmp_path: Path,
) -> None:
    """If pool reserves shift against the quote before signing, /sign blocks before Vault move."""
    orch = _make_orchestrator(tmp_path)
    referred = await orch.run_cycle(
        idempotency_key="r3-toctou-1",
        scenario_hint="refer_large",
    )
    assert referred.record.state == CycleState.SCHEDULED
    assert referred.record.schedule_result is not None
    sched_id = referred.record.schedule_result.schedule_id

    # Simulate 5% adverse pool shift between proposal creation and Guardian signing
    orch.market_oracle.reserve_out = int(  # type: ignore[attr-defined]
        orch.market_oracle.reserve_out * 0.95  # type: ignore[attr-defined]
    )

    with pytest.raises(ScheduleApprovalError, match="R3_MAX_SLIPPAGE_EXCEEDED"):
        await orch.guardian_approve_schedule(
            schedule_id=sched_id,
            guardian_pin=orch.settings.demo_guardian_pin,
        )
    assert sched_id not in orch.execution.signed_schedules  # type: ignore[attr-defined]


async def test_unexecuted_hcs_scheduled_proposals_do_not_consume_24h_r5_budget(
    tmp_path: Path,
) -> None:
    """Unsigned/expired SCHEDULED messages on HCS must never permanently consume 24h R5 spend."""
    orch = _make_orchestrator(tmp_path)
    recent_ts = FIXED_NOW - timedelta(minutes=20)
    msgs = [
        {
            "sequence_number": 23,
            "consensus_timestamp": f"{int(recent_ts.timestamp()) + 10}.000000000",
            "payload": {
                "p": "sentinel-desk-audit-v1",
                "cycle_id": "cyc-unsigned-2",
                "verdict": "REFER",
                "state": "SCHEDULED",
                "amount_in": 2_000_000_000,  # 20 HBAR unsigned
                "schedule_id": "0.0.11755748",
                "rules": ["R7_HITL_ESCALATION"],
            },
        },
        {
            "sequence_number": 22,
            "consensus_timestamp": f"{int(recent_ts.timestamp()) + 5}.000000000",
            "payload": {
                "p": "sentinel-desk-audit-v1",
                "cycle_id": "cyc-unsigned-1",
                "verdict": "REFER",
                "state": "SCHEDULED",
                "amount_in": 2_000_000_000,  # 20 HBAR unsigned
                "schedule_id": "0.0.11755730",
                "rules": ["R7_HITL_ESCALATION"],
            },
        },
        {
            "sequence_number": 21,
            "consensus_timestamp": f"{int(recent_ts.timestamp())}.000000000",
            "payload": {
                "p": "sentinel-desk-audit-v1",
                "cycle_id": "cyc-executed-1",
                "event": "GUARDIAN_SCHEDULE_EXECUTED",
                "verdict": "REFER",
                "state": "SCHEDULE_EXECUTED",
                "amount_in": 1_000_000_000,  # 10 HBAR actually executed
                "schedule_id": "0.0.11755695",
                "swap_tx": "0x" + "cd" * 32,
            },
        },
    ]

    async def history_since(_topic: str, *, since_utc: datetime, max_pages: int = 20):
        _ = (since_utc, max_pages)
        return msgs

    orch.mirror_node.fetch_topic_messages_since = history_since  # type: ignore[attr-defined]
    recent = await orch.list_merged_recent_swaps(
        token_in="0.0.15058", since_utc=FIXED_NOW - timedelta(hours=24)
    )
    assert [s.cycle_id for s in recent] == ["cyc-executed-1"]
    assert sum(s.amount_in_base_units for s in recent) == 1_000_000_000  # 10 HBAR, not 50 HBAR


async def test_cosign_persists_unknown_and_counts_r5_if_swap_raises_after_schedule_sign(
    tmp_path: Path,
) -> None:
    """If execute_swap raises after ScheduleSign succeeds, SQLite stays UNKNOWN and R5 counts it."""
    orch = _make_orchestrator(tmp_path)
    referred = await orch.run_cycle(
        idempotency_key="post-sign-crash",
        scenario_hint="refer_large",
    )
    assert referred.record.state == CycleState.SCHEDULED
    assert referred.record.schedule_result is not None
    sched_id = referred.record.schedule_result.schedule_id

    async def exploding_swap(**_kwargs):
        raise InfrastructureUnavailableError("Hashio RPC dropped", dependency="saucerswap")

    orch.execution.execute_swap = exploding_swap  # type: ignore[method-assign]

    with pytest.raises(InfrastructureUnavailableError, match="Hashio RPC dropped"):
        await orch.guardian_approve_schedule(
            schedule_id=sched_id,
            guardian_pin=orch.settings.demo_guardian_pin,
        )

    saved = orch.ledger.get_cycle_by_schedule_id(sched_id)
    assert saved is not None
    assert saved.state == CycleState.UNKNOWN
    assert saved.schedule_sign_result is not None

    # Spend is counted fail-closed in R5 and the schedule cannot be re-signed
    recent = await orch.list_merged_recent_swaps(
        token_in="0.0.15058", since_utc=FIXED_NOW - timedelta(hours=24)
    )
    assert [s.cycle_id for s in recent] == [referred.record.cycle_id]
    assert sum(s.amount_in_base_units for s in recent) == 1_000_000_000

    with pytest.raises(ScheduleApprovalError, match="UNKNOWN, not SCHEDULED"):
        await orch.guardian_approve_schedule(
            schedule_id=sched_id,
            guardian_pin=orch.settings.demo_guardian_pin,
        )
