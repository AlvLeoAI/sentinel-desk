"""x402 Buyer Client settling HTTP 402 challenges via Blocky402 on Hedera Testnet."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime
from typing import Any

import httpx
from hiero_sdk_python import AccountId, TransactionId, TransferTransaction

from sentinel_desk.adapters.hedera.hcs_anchor import (
    build_testnet_client,
    parse_hedera_private_key,
)
from sentinel_desk.adapters.x402.signal_server import (
    decode_x402_header,
    encode_x402_header,
)
from sentinel_desk.domain.errors import InfrastructureUnavailableError
from sentinel_desk.domain.models import (
    HederaEntityId,
    Identifier,
    MarketRegime,
    PoolSnapshot,
    X402SignalReceipt,
)


def build_partial_signed_hedera_x402_tx_b64(
    *,
    payer_account_id: HederaEntityId,
    payer_private_key: str,
    pay_to_account_id: HederaEntityId,
    fee_payer_account_id: HederaEntityId,
    amount_tinybars: int,
) -> str:
    """Build and partially sign a Hedera TransferTransaction with Blocky402 as feePayer."""
    client = build_testnet_client(payer_account_id, payer_private_key)
    try:
        payer_id = AccountId.from_string(payer_account_id)
        pay_to_id = AccountId.from_string(pay_to_account_id)
        fee_payer_id = AccountId.from_string(fee_payer_account_id)
        payer_key = parse_hedera_private_key(payer_private_key)

        tx = (
            TransferTransaction()
            .add_hbar_transfer(payer_id, -amount_tinybars)
            .add_hbar_transfer(pay_to_id, amount_tinybars)
            .set_transaction_id(TransactionId.generate(fee_payer_id))
            .freeze_with(client)
            .sign(payer_key)
        )
        return base64.b64encode(tx.to_bytes()).decode("ascii")
    finally:
        client.close()


class Blocky402SignalClient:
    """Autonomous x402 buyer client with deterministic max-price guard."""

    def __init__(
        self,
        *,
        signal_url: str,
        facilitator_url: str,
        network: str,
        agent_account_id: HederaEntityId,
        agent_private_key: str,
        max_price_tinybars: int = 10_000_000,  # 0.10 HBAR hard cap per data query
        regime_override: MarketRegime | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.signal_url = signal_url
        self.facilitator_url = facilitator_url
        self.network = network
        self.agent_account_id = agent_account_id
        self.agent_private_key = agent_private_key
        self.max_price_tinybars = max_price_tinybars
        self.regime_override = regime_override
        self._transport = transport

    async def purchase_market_signal(
        self,
        *,
        pool: PoolSnapshot,
        cycle_id: Identifier,
        now_utc: datetime,
    ) -> X402SignalReceipt:
        payload_body: dict[str, Any] = {
            "cycle_id": cycle_id,
            "pool_id": pool.pool_id,
            "reserve_in_base_units": pool.reserve_in_base_units,
            "reserve_out_base_units": pool.reserve_out_base_units,
        }
        if self.regime_override is not None:
            payload_body["regime_override"] = self.regime_override.value

        try:
            async with httpx.AsyncClient(
                timeout=20.0,
                headers={"User-Agent": "SentinelDesk/0.1"},
                transport=self._transport,
            ) as client:
                # 1. Request protected signal -> expect HTTP 402 Payment Required
                first = await client.post(self.signal_url, json=payload_body)
                if first.status_code != 402:
                    raise InfrastructureUnavailableError(
                        f"Expected HTTP 402 challenge from signal server, got {first.status_code}",
                        dependency="x402_signal",
                    )
                req_header = first.headers.get("PAYMENT-REQUIRED")
                if not req_header:
                    raise InfrastructureUnavailableError(
                        "HTTP 402 response missing PAYMENT-REQUIRED header.",
                        dependency="x402_signal",
                    )
                challenge = decode_x402_header(req_header)
                accepts = challenge.get("accepts") or []
                if not accepts:
                    raise InfrastructureUnavailableError(
                        "x402 challenge contained no accepted payment schemes.",
                        dependency="x402_signal",
                    )
                accepted = accepts[0]
                amount = int(accepted["amount"])
                if amount <= 0 or amount > self.max_price_tinybars:
                    raise InfrastructureUnavailableError(
                        f"x402 signal price {amount} exceeds client cap {self.max_price_tinybars}.",
                        dependency="x402_signal",
                    )

                # 2. Construct & partially sign Hedera TransferTransaction (or mock envelope)
                if accepted["network"] == "mock:local":
                    tx_b64 = base64.b64encode(
                        f"mock-tx:{cycle_id}:{amount}:{accepted['payTo']}".encode()
                    ).decode("ascii")
                else:
                    fee_payer = str(accepted["extra"]["feePayer"])
                    tx_b64 = await asyncio.to_thread(
                        build_partial_signed_hedera_x402_tx_b64,
                        payer_account_id=self.agent_account_id,
                        payer_private_key=self.agent_private_key,
                        pay_to_account_id=accepted["payTo"],
                        fee_payer_account_id=fee_payer,
                        amount_tinybars=amount,
                    )

                payment_payload = {
                    "x402Version": 2,
                    "resource": challenge.get("resource", {"url": self.signal_url}),
                    "accepted": accepted,
                    "payload": {"transaction": tx_b64},
                }

                # 3. Retry with PAYMENT-SIGNATURE header -> Blocky402 settles -> receive signal
                second = await client.post(
                    self.signal_url,
                    json=payload_body,
                    headers={"PAYMENT-SIGNATURE": encode_x402_header(payment_payload)},
                )
                if second.status_code != 200:
                    raise InfrastructureUnavailableError(
                        f"x402 paid request failed with HTTP {second.status_code}: {second.text}",
                        dependency="x402_signal",
                    )
                data = second.json()
                return X402SignalReceipt(
                    signal_id=data["signal_id"],
                    provider_url=self.signal_url,
                    regime=MarketRegime(data["regime"]),
                    volatility_bps=int(data["volatility_bps"]),
                    recommended_bias=data["recommended_bias"],
                    summary=data["summary"],
                    payment_network=data["payment_network"],
                    payment_amount_tinybars=int(data["payment_amount_tinybars"]),
                    payment_tx_id=data["payment_tx_id"],
                    facilitator_url=data["facilitator_url"],
                    received_at=now_utc,
                )
        except InfrastructureUnavailableError:
            raise
        except Exception as exc:
            raise InfrastructureUnavailableError(
                f"x402 signal purchase error: {exc}",
                dependency="x402_signal",
            ) from exc


class FakeX402SignalClient:
    """Deterministic offline x402 signal buyer adapter."""

    def __init__(
        self,
        *,
        regime: MarketRegime = MarketRegime.NORMAL,
        volatility_bps: int = 55,
        fail_with: Exception | None = None,
    ) -> None:
        self.regime = regime
        self.volatility_bps = volatility_bps
        self.fail_with = fail_with

    async def purchase_market_signal(
        self,
        *,
        pool: PoolSnapshot,
        cycle_id: Identifier,
        now_utc: datetime,
    ) -> X402SignalReceipt:
        _ = pool
        if self.fail_with is not None:
            raise self.fail_with
        bias = (
            "CAUTION"
            if self.regime in (MarketRegime.HIGH_VOL, MarketRegime.THIN_LIQUIDITY)
            else "ACCUMULATE"
        )
        return X402SignalReceipt(
            signal_id=f"sig-{cycle_id}",
            provider_url="http://127.0.0.1:8000/x402/signal",
            regime=self.regime,
            volatility_bps=self.volatility_bps,
            recommended_bias=bias,
            summary=f"Offline x402 regime={self.regime.value} ({self.volatility_bps} bps).",
            payment_network="mock:local",
            payment_amount_tinybars=1_000_000,
            payment_tx_id=f"mock-x402-tx-{cycle_id}",
            facilitator_url="https://api.testnet.blocky402.com",
            received_at=now_utc,
        )
