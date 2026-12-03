"""Unified SentinelOrchestrator uniting oracle, x402, ADK strategist, guardrails, DeFi, and HCS."""

from __future__ import annotations

import uuid
from datetime import timedelta

from sentinel_desk.config import SentinelSettings, build_default_mandate
from sentinel_desk.domain.errors import ScheduleApprovalError
from sentinel_desk.domain.guardrails import evaluate_trade_proposal
from sentinel_desk.domain.models import (
    CycleState,
    ExecutionStatus,
    FrozenModel,
    HederaEntityId,
    Identifier,
    MarketRegime,
    Verdict,
    canonical_json,
    sha256_digest,
)
from sentinel_desk.domain.ports import (
    ClockPort,
    CycleAuditRecord,
    DeFiExecutionPort,
    HcsAnchorPort,
    HcsAnchorResult,
    HcsIdentityManifest,
    LlmStrategistPort,
    MarketOraclePort,
    MirrorNodePort,
    X402SignalPort,
)
from sentinel_desk.storage.sqlite_ledger import SqliteLedgerRepository


class CycleRunEnvelope(FrozenModel):
    execution_status: ExecutionStatus
    warnings: tuple[str, ...] = ()
    record: CycleAuditRecord


class SentinelOrchestrator:
    """Single deterministic control plane driving every SentinelDesk trading cycle."""

    def __init__(
        self,
        *,
        settings: SentinelSettings,
        clock: ClockPort,
        mirror_node: MirrorNodePort,
        market_oracle: MarketOraclePort,
        x402_signal: X402SignalPort,
        strategist: LlmStrategistPort,
        execution: DeFiExecutionPort,
        hcs_anchor: HcsAnchorPort,
        ledger: SqliteLedgerRepository,
    ) -> None:
        self.settings = settings
        self.clock = clock
        self.mirror_node = mirror_node
        self.market_oracle = market_oracle
        self.x402_signal = x402_signal
        self.strategist = strategist
        self.execution = execution
        self.hcs_anchor = hcs_anchor
        self.ledger = ledger

    async def publish_agent_identity(self) -> HcsAnchorResult:
        """Anchor the HCS-14 Universal Agent ID & Mandate Manifest onto the HCS Audit Topic."""
        now_utc = self.clock.now_utc()
        mandate = build_default_mandate(self.settings, now_utc)
        net = "hedera:testnet" if self.settings.hedera_network == "testnet" else "mock:local"
        manifest = HcsIdentityManifest(
            uaid=self.settings.agent_uaid(),
            agent_account_id=self.settings.agent_account_id,
            guardian_account_id=self.settings.guardian_account_id,
            network=net,
            router_id=self.settings.saucerswap_router_id,
            mandate_id=mandate.mandate_id,
            mandate_hash=sha256_digest(mandate),
            published_at=now_utc,
        )
        return await self.hcs_anchor.publish_identity_manifest(manifest)

    async def run_cycle(
        self,
        *,
        idempotency_key: Identifier | None = None,
        scenario_hint: str | None = None,
        regime_override: MarketRegime | None = None,
    ) -> CycleRunEnvelope:
        now_utc = self.clock.now_utc()
        idem_key = idempotency_key or f"cycle-{uuid.uuid4().hex[:12]}"
        req_hash = sha256_digest(
            {
                "idempotency_key": idem_key,
                "scenario_hint": scenario_hint,
                "regime_override": regime_override.value if regime_override else None,
            }
        )

        # Idempotent replay check before running any external I/O
        existing = self.ledger.get_by_idempotency_key(idem_key)
        if existing is not None:
            # Verify payload matches original reservation (raises 409 on mismatch)
            self.ledger.reserve_cycle(
                cycle_id=existing.cycle_id,
                idempotency_key=idem_key,
                request_hash=req_hash,
                token_in=existing.proposal.token_in,
                amount_in_base_units=existing.proposal.amount_in_base_units,
                now_utc=now_utc,
            )
            return CycleRunEnvelope(
                execution_status=ExecutionStatus.OK,
                warnings=("IDEMPOTENT_REPLAY",),
                record=existing,
            )

        cycle_id = f"cyc-{uuid.uuid4().hex[:12]}"
        mandate = build_default_mandate(self.settings, now_utc)
        pair = mandate.allowed_pairs[0]

        # 1. Read live Hedera Mirror Node + SaucerSwap Pool state
        mirror = await self.mirror_node.fetch_account_snapshot(
            mandate.agent_account_id,
            expected_tokens=(pair.token_in, pair.token_out),
            now_utc=now_utc,
        )
        pool = await self.market_oracle.fetch_pool_snapshot(
            pair.pool_id,
            pair.router_id,
            pair.token_in,
            pair.token_out,
            now_utc,
        )

        # 2. Pay for live market-regime intelligence via x402 (Blocky402)
        if regime_override is not None and hasattr(self.x402_signal, "regime_override"):
            self.x402_signal.regime_override = regime_override  # type: ignore[attr-defined]
        elif regime_override is not None and hasattr(self.x402_signal, "regime"):
            self.x402_signal.regime = regime_override  # type: ignore[attr-defined]

        signal = await self.x402_signal.purchase_market_signal(
            pool=pool,
            cycle_id=cycle_id,
            now_utc=now_utc,
        )

        # 3. Load rolling-window history & ask proposal-only ADK Strategist
        window_start = now_utc - timedelta(seconds=mandate.rolling_window_seconds)
        recent_swaps = self.ledger.list_recent_swaps(
            token_in=pair.token_in,
            since_utc=window_start,
        )
        proposal = await self.strategist.propose_trade(
            mandate=mandate,
            mirror=mirror,
            pool=pool,
            signal=signal,
            recent_swaps=recent_swaps,
            now_utc=now_utc,
            scenario_hint=scenario_hint,
        )

        # 4. Pure deterministic 3-way Guardrail Engine (R1-R7)
        decision = evaluate_trade_proposal(
            mandate=mandate,
            mirror=mirror,
            pool=pool,
            signal=signal,
            proposal=proposal,
            recent_swaps=recent_swaps,
            now_utc=now_utc,
        )

        # 5. Persist-before-dispatch atomic reservation
        self.ledger.reserve_cycle(
            cycle_id=cycle_id,
            idempotency_key=idem_key,
            request_hash=req_hash,
            token_in=proposal.token_in,
            amount_in_base_units=proposal.amount_in_base_units,
            now_utc=now_utc,
        )

        # 6. Route execution strictly by deterministic Verdict
        swap_result = None
        schedule_result = None
        if decision.verdict == Verdict.DECLINED:
            state = CycleState.DECLINED
        elif decision.is_hold:
            state = CycleState.HOLD_RECORDED
        elif decision.verdict == Verdict.APPROVED:
            deadline = int(now_utc.timestamp()) + 300
            swap_result = await self.execution.execute_swap(
                proposal=proposal,
                min_amount_out_base_units=decision.min_amount_out_base_units,
                deadline_epoch=deadline,
                cycle_id=cycle_id,
                now_utc=now_utc,
            )
            state = (
                CycleState.SETTLED
                if swap_result.status == "SETTLED"
                else CycleState.UNKNOWN
            )
        else:
            memo = f"SentinelDesk REFER {cycle_id} {decision.proposal_hash[:12]}"
            schedule_result = await self.execution.create_scheduled_approval(
                proposal=proposal,
                decision=decision,
                cycle_id=cycle_id,
                memo=memo,
                now_utc=now_utc,
            )
            state = CycleState.SCHEDULED

        # 7. Anchor compact decision trace onto Hedera Consensus Service (HCS)
        audit_payload: dict[str, object] = {
            "verdict": decision.verdict.value,
            "state": state.value,
            "mandate_hash": decision.mandate_hash[:16],
            "proposal_hash": decision.proposal_hash[:16],
            "amount_in": proposal.amount_in_base_units,
            "min_out": decision.min_amount_out_base_units,
            "x402_tx": signal.payment_tx_id,
            "regime": signal.regime.value,
            "rules": [f.rule_id.value for f in decision.findings],
            "swap_tx": swap_result.tx_hash if swap_result else None,
            "schedule_id": schedule_result.schedule_id if schedule_result else None,
        }
        hcs_res = await self.hcs_anchor.anchor_decision(
            cycle_id=cycle_id,
            agent_uaid=self.settings.agent_uaid(),
            payload=audit_payload,
        )

        warnings: list[str] = []
        exec_status = ExecutionStatus.OK
        if hcs_res.status == "PENDING_RETRY":
            exec_status = ExecutionStatus.DEGRADED
            warnings.append("HCS_ANCHOR_PENDING_RETRY")
            self.ledger.enqueue_hcs_retry(
                cycle_id=cycle_id,
                payload_json=canonical_json(audit_payload),
                now_utc=now_utc,
            )

        record = CycleAuditRecord(
            cycle_id=cycle_id,
            idempotency_key=idem_key,
            agent_uaid=self.settings.agent_uaid(),
            state=state,
            mandate_id=mandate.mandate_id,
            mandate_hash=decision.mandate_hash,
            mirror_snapshot=mirror,
            pool_snapshot=pool,
            x402_signal=signal,
            proposal=proposal,
            decision=decision,
            swap_result=swap_result,
            schedule_result=schedule_result,
            hcs_anchor=hcs_res,
            created_at=now_utc,
        )
        self.ledger.save_cycle_record(record)
        return CycleRunEnvelope(
            execution_status=exec_status,
            warnings=tuple(warnings),
            record=record,
        )

    async def guardian_approve_schedule(
        self,
        *,
        schedule_id: HederaEntityId,
        guardian_pin: str,
    ) -> CycleRunEnvelope:
        """Co-sign a pending REFER Hedera ScheduleCreate and execute the authorized swap."""
        if guardian_pin != self.settings.demo_guardian_pin:
            raise ScheduleApprovalError("Invalid Guardian approval PIN.")

        record = self.ledger.get_cycle_by_schedule_id(schedule_id)
        if record is None:
            raise ScheduleApprovalError(f"No pending SentinelDesk cycle found for {schedule_id}.")
        if record.state != CycleState.SCHEDULED:
            raise ScheduleApprovalError(
                f"Schedule {schedule_id} is in state {record.state.value}, not SCHEDULED."
            )

        now_utc = self.clock.now_utc()
        sign_res = await self.execution.guardian_sign_schedule(
            schedule_id=schedule_id,
            guardian_account_id=self.settings.guardian_account_id,
            now_utc=now_utc,
        )

        # Once Guardian signs & releases tranche on-chain, execute the authorized swap
        deadline = int(now_utc.timestamp()) + 300
        swap_res = await self.execution.execute_swap(
            proposal=record.proposal,
            min_amount_out_base_units=record.decision.min_amount_out_base_units,
            deadline_epoch=deadline,
            cycle_id=record.cycle_id,
            now_utc=now_utc,
        )

        new_state = (
            CycleState.SCHEDULE_EXECUTED
            if swap_res.status == "SETTLED"
            else CycleState.UNKNOWN
        )
        hcs_res = await self.hcs_anchor.anchor_decision(
            cycle_id=record.cycle_id,
            agent_uaid=record.agent_uaid,
            payload={
                "event": "GUARDIAN_SCHEDULE_EXECUTED",
                "schedule_id": schedule_id,
                "guardian_sign_tx": sign_res.sign_transaction_id,
                "swap_tx": swap_res.tx_hash,
                "state": new_state.value,
            },
        )

        warnings: list[str] = []
        exec_status = ExecutionStatus.OK
        if hcs_res.status == "PENDING_RETRY":
            exec_status = ExecutionStatus.DEGRADED
            warnings.append("HCS_ANCHOR_PENDING_RETRY")

        updated = record.model_copy(
            update={
                "state": new_state,
                "swap_result": swap_res,
                "schedule_sign_result": sign_res,
                "hcs_anchor": hcs_res,
            }
        )
        self.ledger.save_cycle_record(updated)
        return CycleRunEnvelope(
            execution_status=exec_status,
            warnings=tuple(warnings),
            record=updated,
        )
