"""Tests for SQLite WAL ledger, idempotency conflict handling, and HCS outbox."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from sentinel_desk.domain.errors import IdempotencyConflictError
from sentinel_desk.domain.guardrails import evaluate_trade_proposal
from sentinel_desk.domain.models import (
    CycleState,
    MirrorAccountSnapshot,
    PoolSnapshot,
    TradeMandate,
    TradeProposal,
    X402SignalReceipt,
    sha256_digest,
)
from sentinel_desk.domain.ports import CycleAuditRecord
from sentinel_desk.storage.sqlite_ledger import SqliteLedgerRepository
from tests.conftest import FIXED_NOW, WHBAR_ID


def test_sqlite_ledger_round_trip_and_idempotency_conflict(
    tmp_path: Path,
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    repo = SqliteLedgerRepository(tmp_path / "ledger.sqlite3")
    assert repo.health_check() is True

    req_hash = sha256_digest({"scenario": "approved"})
    repo.reserve_cycle(
        cycle_id="cyc-001",
        idempotency_key="idem-001",
        request_hash=req_hash,
        token_in=WHBAR_ID,
        amount_in_base_units=sample_proposal.amount_in_base_units,
        now_utc=FIXED_NOW,
    )

    # Identical retry succeeds idempotently
    repo.reserve_cycle(
        cycle_id="cyc-001",
        idempotency_key="idem-001",
        request_hash=req_hash,
        token_in=WHBAR_ID,
        amount_in_base_units=sample_proposal.amount_in_base_units,
        now_utc=FIXED_NOW,
    )

    # Mismatched payload on same idempotency key raises 409 conflict
    with pytest.raises(IdempotencyConflictError):
        repo.reserve_cycle(
            cycle_id="cyc-002",
            idempotency_key="idem-001",
            request_hash=sha256_digest({"scenario": "different"}),
            token_in=WHBAR_ID,
            amount_in_base_units=sample_proposal.amount_in_base_units,
            now_utc=FIXED_NOW,
        )

    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        proposal=sample_proposal,
        recent_swaps=(),
        now_utc=FIXED_NOW,
    )
    record = CycleAuditRecord(
        cycle_id="cyc-001",
        idempotency_key="idem-001",
        agent_uaid="uaid:aid:sentinel-desk;uid=0.0.7000001",
        state=CycleState.SETTLED,
        mandate_id=sample_mandate.mandate_id,
        mandate_hash=decision.mandate_hash,
        mirror_snapshot=sample_mirror,
        pool_snapshot=sample_pool,
        x402_signal=sample_signal,
        proposal=sample_proposal,
        decision=decision,
        created_at=FIXED_NOW,
    )
    repo.save_cycle_record(record)

    loaded = repo.get_by_idempotency_key("idem-001")
    assert loaded == record

    recent = repo.list_recent_swaps(
        token_in=WHBAR_ID,
        since_utc=FIXED_NOW - timedelta(hours=1),
    )
    assert len(recent) == 1
    assert recent[0].amount_in_base_units == sample_proposal.amount_in_base_units

    repo.enqueue_hcs_retry(cycle_id="cyc-001", payload_json='{"test":1}', now_utc=FIXED_NOW)
    assert repo.pending_hcs_count() == 1
