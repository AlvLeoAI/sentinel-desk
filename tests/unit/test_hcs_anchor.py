"""Tests for HCS-14 identity manifest and HCS decision anchor adapters."""

from __future__ import annotations

import pytest

from sentinel_desk.adapters.hedera.hcs_anchor import (
    FakeHcsAnchorClient,
    LiveTestnetHcsAnchorClient,
)
from sentinel_desk.domain.errors import NetworkGuardError
from sentinel_desk.domain.models import sha256_digest
from sentinel_desk.domain.ports import HcsIdentityManifest
from tests.conftest import AGENT_ID, FIXED_NOW, GUARDIAN_ID, ROUTER_ID


def test_live_hcs_rejects_mainnet() -> None:
    with pytest.raises(NetworkGuardError):
        LiveTestnetHcsAnchorClient(
            network="mainnet",
            topic_id="0.0.7000003",
            operator_account_id=AGENT_ID,
            operator_private_key="0x" + "11" * 32,
        )


async def test_fake_hcs_publishes_hcs14_manifest_and_audit_sequence() -> None:
    hcs = FakeHcsAnchorClient(topic_id="0.0.7000003")
    manifest = HcsIdentityManifest(
        uaid=f"uaid:aid:sentinel-desk;uid={AGENT_ID}",
        agent_account_id=AGENT_ID,
        guardian_account_id=GUARDIAN_ID,
        network="mock:local",
        router_id=ROUTER_ID,
        mandate_id="mandate-v1",
        mandate_hash=sha256_digest({"m": 1}),
        published_at=FIXED_NOW,
    )
    reg = await hcs.publish_identity_manifest(manifest)
    assert reg.status == "ANCHORED"
    assert reg.sequence_number == 1

    audit = await hcs.anchor_decision(
        cycle_id="cyc-1",
        agent_uaid=manifest.uaid,
        payload={"verdict": "APPROVED"},
    )
    assert audit.status == "ANCHORED"
    assert audit.sequence_number == 2
    assert len(hcs.messages) == 2


async def test_fake_hcs_timeout_returns_pending_retry() -> None:
    hcs = FakeHcsAnchorClient(simulate_timeout=True)
    res = await hcs.anchor_decision(
        cycle_id="cyc-timeout",
        agent_uaid="uaid:test",
        payload={"verdict": "REFER"},
    )
    assert res.status == "PENDING_RETRY"
    assert res.sequence_number is None
