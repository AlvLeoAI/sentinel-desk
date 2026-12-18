"""Hedera Consensus Service (HCS) audit anchor and HCS-14 identity manifest publisher."""

from __future__ import annotations

import asyncio
from typing import Any

from sentinel_desk.adapters.hedera._optional import require_hedera_extra
from sentinel_desk.adapters.hedera.receipts import require_success
from sentinel_desk.domain.errors import NetworkGuardError
from sentinel_desk.domain.models import HederaEntityId, Identifier, canonical_json, sha256_digest
from sentinel_desk.domain.ports import HcsAnchorResult, HcsIdentityManifest

try:
    from hiero_sdk_python import (
        AccountId,
        Client,
        PrivateKey,
        TopicId,
        TopicMessageSubmitTransaction,
    )

    _HEDERA_SDK_AVAILABLE = True
except ImportError:  # pragma: no cover - optional legacy hedera extra
    AccountId = None  # type: ignore[assignment]
    Client = None  # type: ignore[assignment]
    PrivateKey = None  # type: ignore[assignment]
    TopicId = None  # type: ignore[assignment]
    TopicMessageSubmitTransaction = None  # type: ignore[assignment]
    _HEDERA_SDK_AVAILABLE = False


def parse_hedera_private_key(raw_key: str) -> Any:
    """Parse hex ECDSA (0x...) or DER-encoded Hedera private keys cleanly."""
    require_hedera_extra("Hedera private key parsing", available=_HEDERA_SDK_AVAILABLE)
    cleaned = raw_key.strip()
    if cleaned.startswith("0x") or cleaned.startswith("0X"):
        cleaned = cleaned[2:]
    if len(cleaned) == 64:
        return PrivateKey.from_string_ecdsa(cleaned)
    return PrivateKey.from_string(cleaned)


def build_testnet_client(account_id: str, private_key: str) -> Any:
    """Create a configured Hedera Testnet hiero-sdk-python Client."""
    require_hedera_extra("Hedera Testnet SDK client", available=_HEDERA_SDK_AVAILABLE)
    client = Client.for_testnet()
    client.set_operator(
        AccountId.from_string(account_id),
        parse_hedera_private_key(private_key),
    )
    return client


def hashscan_topic_url(topic_id: str) -> str:
    return f"https://hashscan.io/testnet/topic/{topic_id}"


class LiveTestnetHcsAnchorClient:
    """Submits HCS-14 identity manifests and per-decision audit logs to Hedera Testnet HCS."""

    def __init__(
        self,
        *,
        network: str,
        topic_id: HederaEntityId,
        operator_account_id: HederaEntityId,
        operator_private_key: str,
        sync_timeout_seconds: float = 6.0,
    ) -> None:
        if network != "testnet":
            raise NetworkGuardError(
                f"LiveTestnetHcsAnchorClient refuses network='{network}'; testnet only."
            )
        require_hedera_extra("LiveTestnetHcsAnchorClient", available=_HEDERA_SDK_AVAILABLE)
        self.topic_id = topic_id
        self.operator_account_id = operator_account_id
        self.operator_private_key = operator_private_key
        self.sync_timeout_seconds = sync_timeout_seconds

    def _submit_sync(self, message: str) -> tuple[int, str | None]:
        client = build_testnet_client(self.operator_account_id, self.operator_private_key)
        try:
            tx = TopicMessageSubmitTransaction(
                topic_id=TopicId.from_string(self.topic_id),
                message=message,
            )
            receipt = tx.execute(client)
            # A rejected message was never anchored; raising sends it to the retry outbox.
            require_success(receipt.status, "the HCS audit message", dependency="hcs")
            seq = int(receipt.topic_sequence_number or 0)
            tx_id = str(receipt.transaction_id) if receipt.transaction_id else None
            return seq, tx_id
        finally:
            client.close()

    async def _submit_envelope(self, envelope: dict[str, Any]) -> HcsAnchorResult:
        raw_json = canonical_json(envelope)
        digest = sha256_digest(envelope)
        try:
            seq, tx_id = await asyncio.wait_for(
                asyncio.to_thread(self._submit_sync, raw_json),
                timeout=self.sync_timeout_seconds,
            )
            return HcsAnchorResult(
                status="ANCHORED",
                topic_id=self.topic_id,
                sequence_number=seq,
                consensus_timestamp=tx_id,
                payload_sha256=digest,
                hashscan_url=hashscan_topic_url(self.topic_id),
            )
        except Exception as exc:
            return HcsAnchorResult(
                status="PENDING_RETRY",
                topic_id=self.topic_id,
                payload_sha256=digest,
                hashscan_url=hashscan_topic_url(self.topic_id),
                retry_reason=f"HCS submit deferred to outbox: {exc}",
            )

    async def publish_identity_manifest(
        self, manifest: HcsIdentityManifest
    ) -> HcsAnchorResult:
        envelope: dict[str, Any] = {
            "p": "hcs-14",
            "op": "register",
            **manifest.model_dump(mode="json"),
        }
        return await self._submit_envelope(envelope)

    async def anchor_decision(
        self,
        *,
        cycle_id: Identifier,
        agent_uaid: str,
        payload: dict[str, object],
    ) -> HcsAnchorResult:
        envelope: dict[str, Any] = {
            "p": "sentinel-desk-audit-v1",
            "cycle_id": cycle_id,
            "agent_uaid": agent_uaid,
            **payload,
        }
        return await self._submit_envelope(envelope)


class FakeHcsAnchorClient:
    """Deterministic offline HCS anchor adapter with optional timeout fault injection."""

    def __init__(
        self,
        *,
        topic_id: HederaEntityId = "0.0.7000003",
        simulate_timeout: bool = False,
    ) -> None:
        self.topic_id = topic_id
        self.simulate_timeout = simulate_timeout
        self.messages: list[dict[str, object]] = []
        self._seq = 0

    async def publish_identity_manifest(
        self, manifest: HcsIdentityManifest
    ) -> HcsAnchorResult:
        envelope: dict[str, object] = {
            "p": "hcs-14",
            "op": "register",
            **manifest.model_dump(mode="json"),
        }
        return self._record(envelope)

    async def anchor_decision(
        self,
        *,
        cycle_id: Identifier,
        agent_uaid: str,
        payload: dict[str, object],
    ) -> HcsAnchorResult:
        envelope: dict[str, object] = {
            "p": "sentinel-desk-audit-v1",
            "cycle_id": cycle_id,
            "agent_uaid": agent_uaid,
            **payload,
        }
        return self._record(envelope)

    def _record(self, envelope: dict[str, object]) -> HcsAnchorResult:
        digest = sha256_digest(envelope)
        if self.simulate_timeout:
            return HcsAnchorResult(
                status="PENDING_RETRY",
                topic_id=self.topic_id,
                payload_sha256=digest,
                hashscan_url=hashscan_topic_url(self.topic_id),
                retry_reason="Simulated HCS sync timeout",
            )
        self._seq += 1
        self.messages.append(envelope)
        return HcsAnchorResult(
            status="ANCHORED",
            topic_id=self.topic_id,
            sequence_number=self._seq,
            consensus_timestamp=f"mock-seq-{self._seq}",
            payload_sha256=digest,
            hashscan_url=hashscan_topic_url(self.topic_id),
        )
