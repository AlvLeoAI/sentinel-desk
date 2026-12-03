"""Tests for DeFi execution adapter: swaps, ScheduleCreate, and Guardian ScheduleSign."""

from __future__ import annotations

import pytest

from sentinel_desk.adapters.hedera.execution import (
    FakeDeFiExecutionAdapter,
    LiveHederaDeFiExecutionAdapter,
)
from sentinel_desk.domain.errors import NetworkGuardError, ScheduleApprovalError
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
