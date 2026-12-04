"""Tests for startup network safety guards and mandate construction."""

from __future__ import annotations

from datetime import timedelta

import pytest

from sentinel_desk.config import (
    SentinelSettings,
    build_default_mandate,
    validate_startup_invariants,
)
from sentinel_desk.domain.errors import NetworkGuardError
from sentinel_desk.domain.models import sha256_digest
from tests.conftest import FIXED_NOW


def test_mainnet_rejected_at_boot() -> None:
    settings = SentinelSettings(hedera_network="mainnet")
    with pytest.raises(NetworkGuardError, match="mainnet"):
        validate_startup_invariants(settings)


def test_testnet_requires_agent_private_key() -> None:
    settings = SentinelSettings(hedera_network="testnet", agent_private_key="")
    with pytest.raises(NetworkGuardError, match="SENTINEL_AGENT_PRIVATE_KEY"):
        validate_startup_invariants(settings)


def test_testnet_rejects_placeholder_account_ids() -> None:
    settings = SentinelSettings(
        hedera_network="testnet",
        agent_private_key="0x" + "11" * 32,
        agent_account_id="0.0.6884662",
        guardian_account_id="0.0.6884663",
        hcs_audit_topic_id="0.0.11718201",
        signal_recipient_account_id="0.0.0000001",
    )
    with pytest.raises(NetworkGuardError, match="placeholder ID"):
        validate_startup_invariants(settings)


def test_mock_mode_boots_cleanly_and_builds_mandate() -> None:
    settings = SentinelSettings(hedera_network="mock")
    validate_startup_invariants(settings)
    m1 = build_default_mandate(settings, FIXED_NOW)
    m2 = build_default_mandate(settings, FIXED_NOW + timedelta(hours=5))
    assert m1.allowed_pairs[0].token_in == "0.0.15058"
    assert m1.allowed_pairs[0].token_out == "0.0.1183558"
    assert sha256_digest(m1) == sha256_digest(m2)
    assert "uaid:aid:sentinel-desk" in settings.agent_uaid()


def test_default_strategist_model_and_deadline() -> None:
    settings = SentinelSettings()
    assert settings.gemini_model == "gemini-4-neon"
    assert settings.llm_timeout_seconds == 30.0
