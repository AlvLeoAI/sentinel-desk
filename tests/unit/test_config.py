"""Tests for startup network safety guards and mandate construction."""

from __future__ import annotations

import pytest

from sentinel_desk.config import (
    SentinelSettings,
    build_default_mandate,
    validate_startup_invariants,
)
from sentinel_desk.domain.errors import NetworkGuardError
from tests.conftest import FIXED_NOW


def test_mainnet_rejected_at_boot() -> None:
    settings = SentinelSettings(hedera_network="mainnet")
    with pytest.raises(NetworkGuardError, match="mainnet"):
        validate_startup_invariants(settings)


def test_testnet_requires_agent_private_key() -> None:
    settings = SentinelSettings(hedera_network="testnet", agent_private_key="")
    with pytest.raises(NetworkGuardError, match="SENTINEL_AGENT_PRIVATE_KEY"):
        validate_startup_invariants(settings)


def test_mock_mode_boots_cleanly_and_builds_mandate() -> None:
    settings = SentinelSettings(hedera_network="mock")
    validate_startup_invariants(settings)
    mandate = build_default_mandate(settings, FIXED_NOW)
    assert mandate.allowed_pairs[0].token_in == "0.0.15058"
    assert mandate.allowed_pairs[0].token_out == "0.0.1183558"
    assert "uaid:aid:sentinel-desk" in settings.agent_uaid()
