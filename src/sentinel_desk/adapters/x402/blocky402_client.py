"""x402 Buyer Client settling HTTP 402 challenges via Blocky402 on Hedera Testnet."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime
from typing import Any

import httpx

from sentinel_desk.adapters.hedera._optional import require_hedera_extra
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

try:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric import utils as asym_utils
    from eth_hash.auto import keccak
    from hiero_sdk_python import AccountId, TransactionId, TransferTransaction
    from hiero_sdk_python.hapi.services import (
        basic_types_pb2,
        transaction_contents_pb2,
        transaction_pb2,
    )

    _HEDERA_X402_SDK_AVAILABLE = True
except ImportError:  # pragma: no cover - optional legacy hedera extra
    hashes = None  # type: ignore[assignment]
    ec = None  # type: ignore[assignment]
    asym_utils = None  # type: ignore[assignment]
    keccak = None  # type: ignore[assignment]
    AccountId = None  # type: ignore[assignment]
    TransactionId = None  # type: ignore[assignment]
    TransferTransaction = None  # type: ignore[assignment]
    basic_types_pb2 = None  # type: ignore[assignment]
    transaction_contents_pb2 = None  # type: ignore[assignment]
    transaction_pb2 = None  # type: ignore[assignment]
    _HEDERA_X402_SDK_AVAILABLE = False

# Order n of secp256k1 curve; JS verifiers (@noble/curves / Blocky402) enforce low-S (s <= n // 2).
SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
SECP256K1_HALF_N = SECP256K1_N // 2


def sign_ecdsa_low_s(private_key_obj: Any, body_bytes: bytes) -> bytes:
    """Sign Hedera transaction body with Keccak-256 and canonical low-S secp256k1 encoding."""
    require_hedera_extra("Hedera x402 ECDSA signing", available=_HEDERA_X402_SDK_AVAILABLE)
    digest = keccak(body_bytes)
    der_sig = private_key_obj.sign(
        digest,
        ec.ECDSA(asym_utils.Prehashed(hashes.SHA256())),
    )
    r, s = asym_utils.decode_dss_signature(der_sig)
    if s > SECP256K1_HALF_N:
        s = SECP256K1_N - s
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def build_partial_signed_hedera_x402_tx_b64(
    *,
    payer_account_id: HederaEntityId,
    payer_private_key: str,
    pay_to_account_id: HederaEntityId,
    fee_payer_account_id: HederaEntityId,
    amount_tinybars: int,
) -> str:
    """Build and partially sign a Hedera TransferTransaction with Blocky402 as feePayer."""
    require_hedera_extra("Hedera x402 transaction signing", available=_HEDERA_X402_SDK_AVAILABLE)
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
            .set_node_account_id(AccountId(0, 0, 3))
            .freeze_with(client)
        )
        if payer_key.is_ed25519():
            tx.sign(payer_key)
            raw_bytes = tx.to_bytes()
        else:
            body_bytes = tx._transaction_body_bytes[tx.node_account_id]
            sig = sign_ecdsa_low_s(payer_key._private_key, body_bytes)
            pub = payer_key.public_key().to_bytes_raw()
            sig_map = basic_types_pb2.SignatureMap(
                sigPair=[basic_types_pb2.SignaturePair(pubKeyPrefix=pub, ECDSA_secp256k1=sig)]
            )
            signed_tx = transaction_contents_pb2.SignedTransaction(
                bodyBytes=body_bytes,
                sigMap=sig_map,
            )
            raw_bytes = transaction_pb2.Transaction(
                signedTransactionBytes=signed_tx.SerializeToString()
            ).SerializeToString()
        return base64.b64encode(raw_bytes).decode("ascii")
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
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.signal_url = signal_url
        self.facilitator_url = facilitator_url
        self.network = network
        self.agent_account_id = agent_account_id
        self.agent_private_key = agent_private_key
        self.max_price_tinybars = max_price_tinybars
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
            "token_in": pool.token_in,
            "token_out": pool.token_out,
            "reserve_in_base_units": pool.reserve_in_base_units,
            "reserve_out_base_units": pool.reserve_out_base_units,
        }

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
                    window_seconds=int(data.get("window_seconds", 0)),
                    sample_count=int(data.get("sample_count", 0)),
                    price_range_bps=int(data.get("price_range_bps", 0)),
                    max_move_bps=int(data.get("max_move_bps", 0)),
                    net_drift_bps=int(data.get("net_drift_bps", 0)),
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
