"""Combined Hedera DeFi execution adapter: SaucerSwap swaps + ScheduleCreate/ScheduleSign HITL."""

from __future__ import annotations

import asyncio
from datetime import datetime

from sentinel_desk.adapters.hedera._optional import require_hedera_extra
from sentinel_desk.adapters.hedera.hcs_anchor import build_testnet_client
from sentinel_desk.adapters.hedera.receipts import require_success
from sentinel_desk.adapters.hedera.saucerswap import SaucerSwapV1SwapClient
from sentinel_desk.domain.errors import (
    InfrastructureUnavailableError,
    NetworkGuardError,
    ScheduleApprovalError,
)
from sentinel_desk.domain.models import (
    BaseUnits,
    GuardrailDecision,
    HederaEntityId,
    Identifier,
    TradeProposal,
    sha256_digest,
)
from sentinel_desk.domain.ports import (
    ScheduleProposalResult,
    ScheduleSignResult,
    SwapExecutionResult,
)

try:
    from hiero_sdk_python import (
        AccountId,
        ScheduleCreateTransaction,
        ScheduleId,
        ScheduleSignTransaction,
        TransferTransaction,
    )

    _HEDERA_SDK_AVAILABLE = True
except ImportError:  # pragma: no cover - optional legacy hedera extra
    AccountId = None  # type: ignore[assignment]
    ScheduleCreateTransaction = None  # type: ignore[assignment]
    ScheduleId = None  # type: ignore[assignment]
    ScheduleSignTransaction = None  # type: ignore[assignment]
    TransferTransaction = None  # type: ignore[assignment]
    _HEDERA_SDK_AVAILABLE = False


def hashscan_schedule_url(schedule_id: str) -> str:
    return f"https://hashscan.io/testnet/schedule/{schedule_id}"


class LiveHederaDeFiExecutionAdapter:
    """Live Hedera Testnet executor uniting SaucerSwap swaps and two-key ScheduleCreate HITL."""

    def __init__(
        self,
        *,
        network: str,
        rpc_url: str,
        agent_account_id: HederaEntityId,
        agent_private_key: str,
        guardian_account_id: HederaEntityId,
        guardian_private_key: str,
    ) -> None:
        if network != "testnet":
            raise NetworkGuardError(
                f"LiveHederaDeFiExecutionAdapter refuses network='{network}'; testnet only."
            )
        require_hedera_extra("LiveHederaDeFiExecutionAdapter", available=_HEDERA_SDK_AVAILABLE)
        self.agent_account_id = agent_account_id
        self.agent_private_key = agent_private_key
        self.guardian_account_id = guardian_account_id
        self.guardian_private_key = guardian_private_key
        self.swap_client = SaucerSwapV1SwapClient(
            network=network,
            rpc_url=rpc_url,
            agent_private_key_hex=agent_private_key,
        )

    async def execute_swap(
        self,
        *,
        proposal: TradeProposal,
        min_amount_out_base_units: BaseUnits,
        deadline_epoch: int,
        cycle_id: Identifier,
        now_utc: datetime,
    ) -> SwapExecutionResult:
        return await self.swap_client.execute_swap(
            proposal=proposal,
            min_amount_out_base_units=min_amount_out_base_units,
            deadline_epoch=deadline_epoch,
            cycle_id=cycle_id,
            now_utc=now_utc,
        )

    def _create_schedule_sync(
        self,
        *,
        amount_tinybars: int,
        memo: str,
        now_utc: datetime,
    ) -> ScheduleProposalResult:
        require_hedera_extra("LiveHederaDeFiExecutionAdapter", available=_HEDERA_SDK_AVAILABLE)
        client = build_testnet_client(self.agent_account_id, self.agent_private_key)
        try:
            guardian_id = AccountId.from_string(self.guardian_account_id)
            agent_id = AccountId.from_string(self.agent_account_id)

            # Debiting Guardian -> crediting Agent guarantees Hedera holds the Schedule
            # in PENDING state until Guardian submits ScheduleSignTransaction.
            inner_transfer = (
                TransferTransaction()
                .add_hbar_transfer(guardian_id, -amount_tinybars)
                .add_hbar_transfer(agent_id, amount_tinybars)
            )
            sched_tx = (
                ScheduleCreateTransaction()
                .set_scheduled_transaction(inner_transfer)
                .set_payer_account_id(agent_id)
                .set_schedule_memo(memo[:100])
            )
            receipt = sched_tx.execute(client)
            require_success(receipt.status, "the Guardian ScheduleCreate")
            schedule_id = str(receipt.schedule_id)
            tx_id = str(receipt.transaction_id)
            return ScheduleProposalResult(
                schedule_id=schedule_id,
                transaction_id=tx_id,
                status="SCHEDULED",
                memo=memo[:100],
                created_at=now_utc,
                hashscan_url=hashscan_schedule_url(schedule_id),
            )
        finally:
            client.close()

    async def create_scheduled_approval(
        self,
        *,
        proposal: TradeProposal,
        decision: GuardrailDecision,
        cycle_id: Identifier,
        memo: str,
        now_utc: datetime,
    ) -> ScheduleProposalResult:
        _ = decision
        try:
            return await asyncio.to_thread(
                self._create_schedule_sync,
                amount_tinybars=proposal.amount_in_base_units,
                memo=memo,
                now_utc=now_utc,
            )
        except InfrastructureUnavailableError:
            raise
        except Exception as exc:
            raise InfrastructureUnavailableError(
                f"Failed to submit Hedera ScheduleCreate for cycle {cycle_id}: {exc}",
                dependency="hedera_schedule",
            ) from exc

    def _guardian_sign_sync(
        self,
        *,
        schedule_id: HederaEntityId,
        now_utc: datetime,
    ) -> ScheduleSignResult:
        require_hedera_extra("LiveHederaDeFiExecutionAdapter", available=_HEDERA_SDK_AVAILABLE)
        if not self.guardian_private_key.strip():
            raise ScheduleApprovalError(
                "SENTINEL_GUARDIAN_PRIVATE_KEY is not configured for ScheduleSign."
            )
        client = build_testnet_client(self.guardian_account_id, self.guardian_private_key)
        try:
            tx = ScheduleSignTransaction(schedule_id=ScheduleId.from_string(schedule_id))
            receipt = tx.execute(client)
            # A rejected signature must never be recorded as executed: the swap follows it.
            require_success(receipt.status, f"ScheduleSign for {schedule_id}")
            tx_id = str(receipt.transaction_id)
            return ScheduleSignResult(
                schedule_id=schedule_id,
                sign_transaction_id=tx_id,
                executed=True,
                signed_by=self.guardian_account_id,
                signed_at=now_utc,
                hashscan_url=hashscan_schedule_url(schedule_id),
            )
        finally:
            client.close()

    async def guardian_sign_schedule(
        self,
        *,
        schedule_id: HederaEntityId,
        guardian_account_id: HederaEntityId,
        now_utc: datetime,
    ) -> ScheduleSignResult:
        if guardian_account_id != self.guardian_account_id:
            raise ScheduleApprovalError(
                f"Unauthorized guardian '{guardian_account_id}'; "
                f"expected '{self.guardian_account_id}'."
            )
        try:
            return await asyncio.to_thread(
                self._guardian_sign_sync,
                schedule_id=schedule_id,
                now_utc=now_utc,
            )
        except (ScheduleApprovalError, InfrastructureUnavailableError):
            raise
        except Exception as exc:
            raise InfrastructureUnavailableError(
                f"Failed to submit Hedera ScheduleSign for {schedule_id}: {exc}",
                dependency="hedera_schedule",
            ) from exc


class FakeDeFiExecutionAdapter:
    """Deterministic offline DeFi execution adapter for unit/integration tests and mock mode."""

    def __init__(self, *, guardian_account_id: HederaEntityId = "0.0.7000002") -> None:
        self.guardian_account_id = guardian_account_id
        self.swaps: list[SwapExecutionResult] = []
        self.schedules: dict[str, ScheduleProposalResult] = {}
        self.signed_schedules: set[str] = set()
        self._counter = 8000000

    async def execute_swap(
        self,
        *,
        proposal: TradeProposal,
        min_amount_out_base_units: BaseUnits,
        deadline_epoch: int,
        cycle_id: Identifier,
        now_utc: datetime,
    ) -> SwapExecutionResult:
        _ = deadline_epoch
        tx_hash = "0x" + sha256_digest({"cycle": cycle_id, "amt": proposal.amount_in_base_units})
        res = SwapExecutionResult(
            tx_hash=tx_hash,
            status="SETTLED",
            amount_in_base_units=proposal.amount_in_base_units,
            amount_out_base_units=min_amount_out_base_units,
            router_id=proposal.router_id,
            executed_at=now_utc,
            hashscan_url=f"https://hashscan.io/testnet/transaction/{tx_hash}",
        )
        self.swaps.append(res)
        return res

    async def create_scheduled_approval(
        self,
        *,
        proposal: TradeProposal,
        decision: GuardrailDecision,
        cycle_id: Identifier,
        memo: str,
        now_utc: datetime,
    ) -> ScheduleProposalResult:
        _ = (proposal, decision)
        self._counter += 1
        schedule_id = f"0.0.{self._counter}"
        res = ScheduleProposalResult(
            schedule_id=schedule_id,
            transaction_id=f"0.0.7000001@{int(now_utc.timestamp())}.{self._counter}",
            status="SCHEDULED",
            memo=memo[:100],
            created_at=now_utc,
            hashscan_url=hashscan_schedule_url(schedule_id),
        )
        self.schedules[schedule_id] = res
        return res

    async def guardian_sign_schedule(
        self,
        *,
        schedule_id: HederaEntityId,
        guardian_account_id: HederaEntityId,
        now_utc: datetime,
    ) -> ScheduleSignResult:
        if guardian_account_id != self.guardian_account_id:
            raise ScheduleApprovalError("Unauthorized guardian account.")
        if schedule_id not in self.schedules:
            raise ScheduleApprovalError(f"Unknown schedule_id '{schedule_id}'.")
        self.signed_schedules.add(schedule_id)
        return ScheduleSignResult(
            schedule_id=schedule_id,
            sign_transaction_id=f"{guardian_account_id}@{int(now_utc.timestamp())}.1",
            executed=True,
            signed_by=guardian_account_id,
            signed_at=now_utc,
            hashscan_url=hashscan_schedule_url(schedule_id),
        )
