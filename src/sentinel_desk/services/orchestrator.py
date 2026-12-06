"""Unified SentinelOrchestrator uniting oracle, x402, ADK strategist, guardrails, DeFi, and HCS."""

from __future__ import annotations

import asyncio
import hmac
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sentinel_desk.adapters.x402.signal_server import MarketSignalEngine, SignalRequestDTO
from sentinel_desk.agent.strategist import build_preset_degraded_proposal
from sentinel_desk.config import SentinelSettings, build_default_mandate
from sentinel_desk.domain.errors import (
    DailyLlmBudgetExceededError,
    InfrastructureUnavailableError,
    ScheduleApprovalError,
    SimulationOnlyParameterError,
)
from sentinel_desk.domain.guardrails import (
    evaluate_trade_proposal,
    revalidate_scheduled_approval,
)
from sentinel_desk.domain.models import (
    CycleState,
    ExecutionStatus,
    FrozenModel,
    HederaEntityId,
    HistoricalSwap,
    Identifier,
    MarketRegime,
    Verdict,
    X402SignalReceipt,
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
        signal_engine: MarketSignalEngine,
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
        self.signal_engine = signal_engine
        self.strategist = strategist
        self.execution = execution
        self.hcs_anchor = hcs_anchor
        self.ledger = ledger
        # Single-instance assumption (Cloud Run max-instances=1): serializes /sign R1+R3+R5
        # revalidation and settlement within this process. In a multi-instance setup, a
        # database-level lock or an atomic transaction would be required.
        self._guardian_sign_lock = asyncio.Lock()

    async def publish_agent_identity(
        self,
        *,
        operator_pin: str | None = None,
    ) -> HcsAnchorResult:
        """Anchor the HCS-14 Universal Agent ID & Mandate Manifest onto the HCS Audit Topic."""
        if self.settings.demo_live_pin and not hmac.compare_digest(
            operator_pin or "", self.settings.demo_live_pin
        ):
            raise ScheduleApprovalError("Operator PIN required to publish HCS-14 identity.")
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

    async def fetch_hydrated_hcs_records(self, *, limit: int = 25) -> list[dict[str, Any]]:
        """Reconstruct audited cycle summaries from Mirror Node HCS messages for cold-start UI."""
        if not hasattr(self.mirror_node, "fetch_topic_messages"):
            return []
        raw_msgs = await self.mirror_node.fetch_topic_messages(
            self.settings.hcs_audit_topic_id,
            limit=limit,
        )
        return self._summarize_hcs_messages(raw_msgs)

    def _summarize_hcs_messages(self, raw_msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Fold decoded audit messages (newest first) into one summary per cycle."""
        by_cycle: dict[str, dict[str, Any]] = {}
        # Process oldest -> newest so GUARDIAN_SCHEDULE_EXECUTED updates earlier REFER entry
        for msg in reversed(raw_msgs):
            payload = msg.get("payload")
            if not isinstance(payload, dict):
                continue
            if payload.get("p") != "sentinel-desk-audit-v1":
                continue
            cid = str(payload.get("cycle_id") or "")
            if not cid:
                continue
            ts_raw = str(msg.get("consensus_timestamp") or "")
            iso_ts = ""
            if ts_raw and "." in ts_raw:
                try:
                    iso_ts = datetime.fromtimestamp(int(ts_raw.split(".")[0]), tz=UTC).isoformat()
                except ValueError:
                    iso_ts = ts_raw

            if payload.get("event") == "GUARDIAN_SCHEDULE_EXECUTED":
                if cid in by_cycle:
                    by_cycle[cid]["state"] = payload.get("state", "SCHEDULE_EXECUTED")
                    by_cycle[cid]["guardian_sign_tx"] = payload.get("guardian_sign_tx")
                    by_cycle[cid]["swap_tx"] = payload.get("swap_tx")
                    by_cycle[cid]["hcs_sequence_number"] = msg.get("sequence_number")
                    by_cycle[cid]["consensus_timestamp_utc"] = iso_ts or by_cycle[cid].get(
                        "consensus_timestamp_utc", ""
                    )
                    if payload.get("amount_in") is not None and not by_cycle[cid].get(
                        "amount_in_base_units"
                    ):
                        by_cycle[cid]["amount_in_base_units"] = int(payload["amount_in"] or 0)
                else:
                    # Earlier REFER aged past the 24h window, but Guardian executed inside it.
                    by_cycle[cid] = {
                        "source": "hcs_mirror",
                        "cycle_id": cid,
                        "verdict": payload.get("verdict") or Verdict.REFER.value,
                        "primary_rule": None,
                        "rules": [],
                        "state": payload.get("state", "SCHEDULE_EXECUTED"),
                        "amount_in_base_units": int(payload.get("amount_in") or 0),
                        "min_amount_out_base_units": 0,
                        "mandate_hash": payload.get("mandate_hash", ""),
                        "proposal_hash": "",
                        "regime": "NORMAL",
                        "x402_tx": None,
                        "swap_tx": payload.get("swap_tx"),
                        "schedule_id": payload.get("schedule_id"),
                        "guardian_sign_tx": payload.get("guardian_sign_tx"),
                        "trigger": None,
                        "hcs_sequence_number": msg.get("sequence_number"),
                        "consensus_timestamp_utc": iso_ts,
                        "hcs_topic_id": self.settings.hcs_audit_topic_id,
                    }
                continue

            rules = list(payload.get("rules") or [])
            primary_rule = payload.get("primary_rule")
            if primary_rule is None and rules:
                primary_rule = rules[0]
            by_cycle[cid] = {
                "source": "hcs_mirror",
                "cycle_id": cid,
                "verdict": payload.get("verdict", "UNKNOWN"),
                "primary_rule": primary_rule,
                "rules": rules,
                "state": payload.get("state", "UNKNOWN"),
                "amount_in_base_units": int(payload.get("amount_in") or 0),
                "min_amount_out_base_units": int(payload.get("min_out") or 0),
                "mandate_hash": payload.get("mandate_hash", ""),
                "proposal_hash": payload.get("proposal_hash", ""),
                "regime": payload.get("regime", "NORMAL"),
                "x402_tx": payload.get("x402_tx"),
                "swap_tx": payload.get("swap_tx"),
                "schedule_id": payload.get("schedule_id"),
                "guardian_sign_tx": None,
                "trigger": payload.get("trigger"),
                "hcs_sequence_number": msg.get("sequence_number"),
                "consensus_timestamp_utc": iso_ts,
                "hcs_topic_id": self.settings.hcs_audit_topic_id,
            }

        items = list(by_cycle.values())
        items.sort(key=lambda r: int(r.get("hcs_sequence_number") or 0), reverse=True)
        return items

    async def list_merged_recent_swaps(
        self,
        *,
        token_in: HederaEntityId,
        since_utc: datetime,
    ) -> tuple[HistoricalSwap, ...]:
        """Merge SQLite WAL swaps with HCS Mirror Node history so cold starts preserve R5/R6.

        The HCS side is read by time window, not by message count, and fails closed: limits are
        never evaluated against a history that may be missing swaps.
        """
        local_swaps = list(
            self.ledger.list_recent_swaps(token_in=token_in, since_utc=since_utc)
        )
        seen = {s.cycle_id for s in local_swaps}
        if hasattr(self.mirror_node, "fetch_topic_messages_since"):
            hcs_records = self._summarize_hcs_messages(
                await self.mirror_node.fetch_topic_messages_since(
                    self.settings.hcs_audit_topic_id,
                    since_utc=since_utc,
                )
            )
        else:
            hcs_records = await self.fetch_hydrated_hcs_records(limit=25)
        for item in hcs_records:
            cid = str(item.get("cycle_id") or "")
            if not cid or cid in seen:
                continue
            state_raw = str(item.get("state") or "")
            if state_raw not in (
                CycleState.SETTLED.value,
                CycleState.SCHEDULE_EXECUTED.value,
                CycleState.UNKNOWN.value,
            ):
                continue
            verdict_raw = str(item.get("verdict") or "")
            if verdict_raw not in (Verdict.APPROVED.value, Verdict.REFER.value):
                continue
            amt = int(item.get("amount_in_base_units") or 0)
            ts_str = str(item.get("consensus_timestamp_utc") or "")
            if amt <= 0 or not ts_str:
                continue
            try:
                executed_at = datetime.fromisoformat(ts_str)
            except ValueError:
                continue
            if executed_at >= since_utc:
                seen.add(cid)
                local_swaps.append(
                    HistoricalSwap(
                        cycle_id=cid,
                        token_in=token_in,
                        amount_in_base_units=amt,
                        executed_at=executed_at,
                        verdict=Verdict(verdict_raw),
                    )
                )
        return tuple(local_swaps)

    async def run_cycle(
        self,
        *,
        idempotency_key: Identifier | None = None,
        scenario_hint: str | None = None,
        regime_override: MarketRegime | None = None,
        simulate_prior_structuring: bool = False,
        dry_run: bool = False,
        operator_pin: str | None = None,
        trigger_schedule_id: HederaEntityId | None = None,
        internally_authorized: bool = False,
    ) -> CycleRunEnvelope:
        # `internally_authorized` is set only by the in-process heartbeat, which an operator
        # armed with the PIN; the HTTP route never passes it.
        has_valid_live_pin = bool(
            self.settings.demo_live_pin
            and hmac.compare_digest(operator_pin or "", self.settings.demo_live_pin)
        )
        if (
            not dry_run
            and not internally_authorized
            and self.settings.demo_live_pin
            and not has_valid_live_pin
        ):
            raise ScheduleApprovalError(
                "Live on-chain execution requires the Operator PIN "
                "(or switch to Dry-Run Simulation mode for zero-spend testing)."
            )

        if regime_override is not None and not dry_run:
            raise SimulationOnlyParameterError(
                "regime_override is a Dry-Run stress parameter; live cycles always act on the "
                "measured x402 market signal."
            )
        if simulate_prior_structuring and not dry_run:
            raise SimulationOnlyParameterError(
                "simulate_prior_structuring is a Dry-Run stress parameter; live cycles always "
                "evaluate R6 against real persisted 24h swap history."
            )

        now_utc = self.clock.now_utc()
        idem_key = idempotency_key or f"cycle-{uuid.uuid4().hex[:12]}"
        req_hash = sha256_digest(
            {
                "idempotency_key": idem_key,
                "scenario_hint": scenario_hint,
                "regime_override": regime_override.value if regime_override else None,
                "simulate_prior_structuring": simulate_prior_structuring,
                "dry_run": dry_run,
            }
        )

        # Idempotent replay check before running any external I/O
        if not dry_run:
            existing = self.ledger.get_by_idempotency_key(idem_key)
            if existing is not None:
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

        # Hard daily Gemini budget gate (before any x402 payment or LLM call)
        if self.settings.llm_mode == "live" and self.settings.max_daily_llm_calls > 0:
            utc_day = now_utc.strftime("%Y-%m-%d")
            has_operator_authority = internally_authorized or has_valid_live_pin
            effective_limit = self.settings.max_daily_llm_calls + (
                self.settings.operator_llm_reserve_calls if has_operator_authority else 0
            )
            allowed, used = self.ledger.try_consume_daily_llm_budget(
                utc_day=utc_day,
                limit=effective_limit,
            )
            if not allowed:
                raise DailyLlmBudgetExceededError(
                    f"Daily Gemini strategist budget reached ({used}/{effective_limit} UTC calls "
                    "today). Budget resets at 00:00 UTC — 0 HBAR moved.",
                    dependency="llm_strategist",
                )

        cycle_id = f"cyc-{uuid.uuid4().hex[:12]}"
        mandate = build_default_mandate(self.settings, now_utc)
        pair = mandate.allowed_pairs[0]

        # 1. Read live Hedera Mirror Node (Agent + Guardian Vault) + SaucerSwap Pool state
        mirror = await self.mirror_node.fetch_account_snapshot(
            mandate.agent_account_id,
            expected_tokens=(pair.token_in, pair.token_out),
            now_utc=now_utc,
        )
        guardian_snap = await self.mirror_node.fetch_account_snapshot(
            mandate.guardian_account_id,
            expected_tokens=(pair.token_in,),
            now_utc=now_utc,
        )
        pool = await self.market_oracle.fetch_pool_snapshot(
            pair.pool_id,
            pair.router_id,
            pair.token_in,
            pair.token_out,
            now_utc,
        )

        # 2. Acquire market-regime signal (live x402 via Blocky402 OR zero-spend dry-run)
        if dry_run:
            sig_dto = SignalRequestDTO(
                cycle_id=cycle_id,
                pool_id=pool.pool_id,
                token_in=pool.token_in,
                token_out=pool.token_out,
                reserve_in_base_units=pool.reserve_in_base_units,
                reserve_out_base_units=pool.reserve_out_base_units,
            )
            computed = await self.signal_engine.build_signal(sig_dto, now_utc=now_utc)
            regime = MarketRegime(computed["regime"])
            bias = computed["recommended_bias"]
            summary = computed["summary"]
            if regime_override is not None:
                # Stress scenario: force the regime but keep the measured numbers, labelled.
                regime = regime_override
                stressed = regime_override in (MarketRegime.HIGH_VOL, MarketRegime.THIN_LIQUIDITY)
                bias = "CAUTION" if stressed else "ACCUMULATE"
                summary = (
                    f"SIMULATED {regime_override.value} stress regime (Dry-Run operator "
                    f"override). Measured signal was {summary}"
                )
            signal = X402SignalReceipt(
                signal_id=computed["signal_id"],
                provider_url=self.settings.signal_oracle_url,
                regime=regime,
                volatility_bps=int(computed["volatility_bps"]),
                recommended_bias=bias,
                summary=summary,
                payment_network="mock:local",
                payment_amount_tinybars=0,
                payment_tx_id="dry-run-no-x402-spend",
                facilitator_url=self.settings.blocky402_facilitator_url,
                received_at=now_utc,
                window_seconds=int(computed["window_seconds"]),
                sample_count=int(computed["sample_count"]),
                price_range_bps=int(computed["price_range_bps"]),
                max_move_bps=int(computed["max_move_bps"]),
                net_drift_bps=int(computed["net_drift_bps"]),
                regime_simulated=regime_override is not None,
            )
        else:
            signal = await self.x402_signal.purchase_market_signal(
                pool=pool,
                cycle_id=cycle_id,
                now_utc=now_utc,
            )

        # 3. Load rolling-window history (SQLite + HCS hydrated) & ask ADK Strategist
        window_start = now_utc - timedelta(seconds=mandate.rolling_window_seconds)
        recent_swaps = await self.list_merged_recent_swaps(
            token_in=pair.token_in,
            since_utc=window_start,
        )
        if dry_run and simulate_prior_structuring:
            # Dry-Run stress scenario: replay 2 prior sub-threshold (4.50 HBAR) swaps inside 24h
            # so a 3rd 4.50 HBAR split deterministically trips R6 (13.50 > 10.00 HBAR).
            sim_amt = min(450_000_000, mandate.auto_approve_limit_base_units)
            simulated_prior = (
                HistoricalSwap(
                    cycle_id="sim-prior-structuring-1",
                    token_in=pair.token_in,
                    amount_in_base_units=sim_amt,
                    executed_at=now_utc - timedelta(minutes=12),
                    verdict=Verdict.APPROVED,
                ),
                HistoricalSwap(
                    cycle_id="sim-prior-structuring-2",
                    token_in=pair.token_in,
                    amount_in_base_units=sim_amt,
                    executed_at=now_utc - timedelta(minutes=6),
                    verdict=Verdict.APPROVED,
                ),
            )
            recent_swaps = (*recent_swaps, *simulated_prior)
        dry_run_strategist_degraded = False
        try:
            proposal = await self.strategist.propose_trade(
                mandate=mandate,
                mirror=mirror,
                pool=pool,
                signal=signal,
                recent_swaps=recent_swaps,
                now_utc=now_utc,
                scenario_hint=scenario_hint,
            )
        except InfrastructureUnavailableError as exc:
            if dry_run and exc.dependency == "llm_strategist":
                fallback_prop = build_preset_degraded_proposal(
                    mandate=mandate,
                    pool=pool,
                    signal=signal,
                    scenario_hint=scenario_hint,
                )
                if fallback_prop is not None:
                    proposal = fallback_prop
                    dry_run_strategist_degraded = True
                else:
                    raise
            else:
                raise

        # 4. Pure deterministic 3-way Guardrail Engine (R1-R7)
        decision = evaluate_trade_proposal(
            mandate=mandate,
            mirror=mirror,
            pool=pool,
            signal=signal,
            proposal=proposal,
            recent_swaps=recent_swaps,
            now_utc=now_utc,
            guardian_hbar_tinybars=guardian_snap.hbar_tinybars,
        )

        if dry_run:
            state = (
                CycleState.DECLINED
                if decision.verdict == Verdict.DECLINED
                else CycleState.HOLD_RECORDED
                if decision.is_hold
                else CycleState.PROPOSED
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
                created_at=now_utc,
            )
            dry_warnings = ["DRY_RUN_NO_ONCHAIN_SPEND"]
            if simulate_prior_structuring:
                dry_warnings.append("SIMULATED_PRIOR_SWAPS_FOR_R6")
            if dry_run_strategist_degraded:
                dry_warnings.append("LLM_STRATEGIST_UNAVAILABLE_FALLBACK")
            return CycleRunEnvelope(
                execution_status=(
                    ExecutionStatus.DEGRADED
                    if dry_run_strategist_degraded
                    else ExecutionStatus.OK
                ),
                warnings=tuple(dry_warnings),
                record=record,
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
            "primary_rule": decision.primary_rule.value if decision.primary_rule else None,
            "state": state.value,
            "mandate_hash": decision.mandate_hash[:16],
            "proposal_hash": decision.proposal_hash[:16],
            "amount_in": proposal.amount_in_base_units,
            "min_out": decision.min_amount_out_base_units,
            "x402_tx": signal.payment_tx_id,
            "regime": signal.regime.value,
            "rules": [f.rule_id.value for f in decision.findings],
            "dissent": proposal.strategist_dissent,
            "trigger": trigger_schedule_id,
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
            trigger_schedule_id=trigger_schedule_id,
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
        if not hmac.compare_digest(guardian_pin, self.settings.demo_guardian_pin):
            raise ScheduleApprovalError("Invalid Guardian approval PIN.")

        async with self._guardian_sign_lock:
            record = self.ledger.get_cycle_by_schedule_id(schedule_id)
            if record is None:
                raise ScheduleApprovalError(
                    f"No pending SentinelDesk cycle found for {schedule_id}."
                )
            if record.state != CycleState.SCHEDULED:
                raise ScheduleApprovalError(
                    f"Schedule {schedule_id} is in state {record.state.value}, not SCHEDULED."
                )

            now_utc = self.clock.now_utc()
            # Revalidate R1 (active/unrevoked mandate), R3 (live pool quote & impact), and
            # R5 (rolling 24h spend cap) immediately before releasing Vault funds via ScheduleSign.
            mandate = build_default_mandate(self.settings, now_utc)
            pair = mandate.allowed_pairs[0]
            fresh_pool = await self.market_oracle.fetch_pool_snapshot(
                pair.pool_id,
                pair.router_id,
                pair.token_in,
                pair.token_out,
                now_utc,
            )
            window_start = now_utc - timedelta(seconds=mandate.rolling_window_seconds)
            recent_swaps = tuple(
                s
                for s in await self.list_merged_recent_swaps(
                    token_in=record.proposal.token_in,
                    since_utc=window_start,
                )
                if s.cycle_id != record.cycle_id
            )
            blocking = revalidate_scheduled_approval(
                mandate=mandate,
                pool=fresh_pool,
                proposal=record.proposal,
                quoted_min_amount_out_base_units=record.decision.min_amount_out_base_units,
                recent_swaps=recent_swaps,
                now_utc=now_utc,
            )
            if blocking:
                primary = blocking[0]
                raise ScheduleApprovalError(
                    f"Co-sign blocked by {primary.rule_id.value} before ScheduleSign: "
                    f"{primary.detail}"
                )

            sign_res = await self.execution.guardian_sign_schedule(
                schedule_id=schedule_id,
                guardian_account_id=self.settings.guardian_account_id,
                now_utc=now_utc,
            )

            # Write-ahead fail-closed persistence: once ScheduleSign succeeds on Hedera,
            # funds have left the Vault. Persist UNKNOWN immediately so any subsequent swap
            # or HCS exception (or process crash) cannot leave the row in SCHEDULED or drop
            # the spend from R5.
            post_sign_record = record.model_copy(
                update={
                    "state": CycleState.UNKNOWN,
                    "schedule_sign_result": sign_res,
                }
            )
            self.ledger.save_cycle_record(post_sign_record)

            # Allow scheduled Vault -> Agent tranche transfer to finalize on Hedera consensus
            # before the low-float Agent sub-account submits the Tier-2 SaucerSwap EVM tx.
            if self.settings.hedera_network == "testnet":
                await asyncio.sleep(3.0)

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
            post_swap_record = post_sign_record.model_copy(
                update={
                    "state": new_state,
                    "swap_result": swap_res,
                }
            )
            self.ledger.save_cycle_record(post_swap_record)

            hcs_res = await self.hcs_anchor.anchor_decision(
                cycle_id=record.cycle_id,
                agent_uaid=record.agent_uaid,
                payload={
                    "event": "GUARDIAN_SCHEDULE_EXECUTED",
                    "verdict": record.decision.verdict.value,
                    "amount_in": record.proposal.amount_in_base_units,
                    "mandate_hash": record.mandate_hash[:16],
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

            updated = post_swap_record.model_copy(
                update={
                    "hcs_anchor": hcs_res,
                }
            )
            self.ledger.save_cycle_record(updated)
            return CycleRunEnvelope(
                execution_status=exec_status,
                warnings=tuple(warnings),
                record=updated,
            )
