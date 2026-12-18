"""Tests for DeFi execution adapter: swaps, ScheduleCreate, and Guardian ScheduleSign."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from sentinel_desk.adapters.hedera.execution import (
    FakeDeFiExecutionAdapter,
    LiveHederaDeFiExecutionAdapter,
)
from sentinel_desk.domain.errors import (
    InfrastructureUnavailableError,
    NetworkGuardError,
    ScheduleApprovalError,
)
from sentinel_desk.domain.guardrails import evaluate_trade_proposal
from sentinel_desk.domain.models import (
    MirrorAccountSnapshot,
    PoolSnapshot,
    TradeMandate,
    TradeProposal,
    X402SignalReceipt,
)
from tests.conftest import AGENT_ID, FIXED_NOW, GUARDIAN_ID


def test_live_execution_adapter_blocks_mainnet() -> None:
    with pytest.raises(NetworkGuardError):
        LiveHederaDeFiExecutionAdapter(
            network="mainnet",
            rpc_url="https://mainnet.hashio.io/api",
            agent_account_id=AGENT_ID,
            agent_private_key="0x" + "11" * 32,
            guardian_account_id=GUARDIAN_ID,
            guardian_private_key="0x" + "22" * 32,
        )


async def test_fake_execution_adapter_swap_and_schedule_sign_lifecycle(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    adapter = FakeDeFiExecutionAdapter(guardian_account_id=GUARDIAN_ID)
    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        proposal=sample_proposal,
        recent_swaps=(),
        now_utc=FIXED_NOW,
    )

    swap = await adapter.execute_swap(
        proposal=sample_proposal,
        min_amount_out_base_units=decision.min_amount_out_base_units,
        deadline_epoch=int(FIXED_NOW.timestamp()) + 300,
        cycle_id="cyc-swap-1",
        now_utc=FIXED_NOW,
    )
    assert swap.status == "SETTLED"
    assert swap.hashscan_url.startswith("https://hashscan.io/testnet/transaction/0x")

    sched = await adapter.create_scheduled_approval(
        proposal=sample_proposal,
        decision=decision,
        cycle_id="cyc-refer-1",
        memo="SentinelDesk REFER cyc-refer-1",
        now_utc=FIXED_NOW,
    )
    assert sched.status == "SCHEDULED"

    with pytest.raises(ScheduleApprovalError):
        await adapter.guardian_sign_schedule(
            schedule_id=sched.schedule_id,
            guardian_account_id=AGENT_ID,  # Wrong signer must be rejected
            now_utc=FIXED_NOW,
        )

    signed = await adapter.guardian_sign_schedule(
        schedule_id=sched.schedule_id,
        guardian_account_id=GUARDIAN_ID,
        now_utc=FIXED_NOW,
    )
    assert signed.executed is True
    assert signed.signed_by == GUARDIAN_ID


def _live_adapter_with_receipt(
    monkeypatch: pytest.MonkeyPatch, *, status: int
) -> LiveHederaDeFiExecutionAdapter:
    """Live adapter whose Hedera SDK calls return a scripted receipt instead of hitting Testnet."""
    module = "sentinel_desk.adapters.hedera.execution"
    receipt = SimpleNamespace(
        status=status,
        schedule_id="0.0.4242",
        transaction_id="0.0.7000001@1796400000.000000001",
    )

    class _ScriptedTx:
        def __init__(self, **_kwargs: object) -> None:
            pass

        def __getattr__(self, _name: str):
            return lambda *_args, **_kwargs: self

        def execute(self, _client: object) -> SimpleNamespace:
            return receipt

    monkeypatch.setattr(
        f"{module}.build_testnet_client", lambda *_a: SimpleNamespace(close=lambda: None)
    )
    monkeypatch.setattr(f"{module}.ScheduleSignTransaction", _ScriptedTx)
    monkeypatch.setattr(f"{module}.ScheduleCreateTransaction", _ScriptedTx)
    monkeypatch.setattr(f"{module}.TransferTransaction", _ScriptedTx)

    adapter = object.__new__(LiveHederaDeFiExecutionAdapter)
    adapter.agent_account_id = AGENT_ID
    adapter.agent_private_key = "0x" + "11" * 32
    adapter.guardian_account_id = GUARDIAN_ID
    adapter.guardian_private_key = "0x" + "22" * 32
    return adapter


@pytest.mark.hedera_extra
async def test_guardian_sign_rejected_by_hedera_is_never_reported_as_executed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hiero_sdk_python import ResponseCode

    adapter = _live_adapter_with_receipt(
        monkeypatch, status=int(ResponseCode.SCHEDULE_ALREADY_EXECUTED)
    )
    with pytest.raises(InfrastructureUnavailableError, match="SCHEDULE_ALREADY_EXECUTED"):
        await adapter.guardian_sign_schedule(
            schedule_id="0.0.4242",
            guardian_account_id=GUARDIAN_ID,
            now_utc=FIXED_NOW,
        )


@pytest.mark.hedera_extra
async def test_guardian_sign_accepted_by_hedera_is_reported_as_executed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hiero_sdk_python import ResponseCode

    adapter = _live_adapter_with_receipt(monkeypatch, status=int(ResponseCode.SUCCESS))
    result = await adapter.guardian_sign_schedule(
        schedule_id="0.0.4242",
        guardian_account_id=GUARDIAN_ID,
        now_utc=FIXED_NOW,
    )
    assert result.executed is True
    assert result.schedule_id == "0.0.4242"


@pytest.mark.hedera_extra
async def test_refer_schedule_create_rejected_by_hedera_raises_instead_of_scheduling(
    monkeypatch: pytest.MonkeyPatch,
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    from hiero_sdk_python import ResponseCode

    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        proposal=sample_proposal,
        recent_swaps=(),
        now_utc=FIXED_NOW,
    )
    rejected = _live_adapter_with_receipt(
        monkeypatch, status=int(ResponseCode.INSUFFICIENT_PAYER_BALANCE)
    )
    with pytest.raises(InfrastructureUnavailableError, match="INSUFFICIENT_PAYER_BALANCE"):
        await rejected.create_scheduled_approval(
            proposal=sample_proposal,
            decision=decision,
            cycle_id="cyc-refer-1",
            memo="SentinelDesk REFER cyc-refer-1",
            now_utc=FIXED_NOW,
        )

    accepted = _live_adapter_with_receipt(monkeypatch, status=int(ResponseCode.SUCCESS))
    result = await accepted.create_scheduled_approval(
        proposal=sample_proposal,
        decision=decision,
        cycle_id="cyc-refer-1",
        memo="SentinelDesk REFER cyc-refer-1",
        now_utc=FIXED_NOW,
    )
    assert result.status == "SCHEDULED"
    assert result.schedule_id == "0.0.4242"
