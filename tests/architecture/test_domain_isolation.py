"""AST and runtime sys.meta_path isolation tests enforcing a pure domain core."""

from __future__ import annotations

import ast
import importlib
import sys
import tomllib
from importlib.abc import MetaPathFinder
from pathlib import Path

import pytest

from sentinel_desk.domain.errors import InfrastructureUnavailableError
from sentinel_desk.domain.guardrails import evaluate_trade_proposal
from sentinel_desk.domain.models import (
    MirrorAccountSnapshot,
    PoolSnapshot,
    TradeMandate,
    TradeProposal,
    Verdict,
    X402SignalReceipt,
)
from tests.conftest import FIXED_NOW

DOMAIN_DIR = Path(__file__).resolve().parents[2] / "src" / "sentinel_desk" / "domain"

FORBIDDEN_ROOT_IMPORTS = frozenset(
    {
        "fastapi",
        "starlette",
        "httpx",
        "requests",
        "aiohttp",
        "web3",
        "hiero_sdk_python",
        "hedera_agent_kit",
        "google",
        "sqlite3",
        "sqlalchemy",
        "streamlit",
        "os",
    }
)


def test_domain_has_no_forbidden_imports_or_wall_clock_calls() -> None:
    for path in sorted(DOMAIN_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root not in FORBIDDEN_ROOT_IMPORTS, (
                        f"Forbidden import '{alias.name}' in {path.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0]
                assert root not in FORBIDDEN_ROOT_IMPORTS, (
                    f"Forbidden import from '{node.module}' in {path.name}"
                )
            elif isinstance(node, ast.Attribute) and node.attr in ("now", "today", "utcnow"):
                raise AssertionError(f"Forbidden wall-clock call '.{node.attr}' in {path.name}")


class _BlockingFinder(MetaPathFinder):
    def find_spec(self, fullname: str, path: object = None, target: object = None):
        if fullname.split(".")[0] in FORBIDDEN_ROOT_IMPORTS:
            raise ImportError(f"Runtime isolation blocked forbidden import: {fullname}")
        return None


def test_domain_runs_under_runtime_import_blocker(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    blocker = _BlockingFinder()
    sys.meta_path.insert(0, blocker)
    try:
        importlib.reload(importlib.import_module("sentinel_desk.domain.guardrails"))
        decision = evaluate_trade_proposal(
            mandate=sample_mandate,
            mirror=sample_mirror,
            pool=sample_pool,
            signal=sample_signal,
            proposal=sample_proposal,
            recent_swaps=(),
            now_utc=FIXED_NOW,
        )
        assert decision.verdict == Verdict.APPROVED
    finally:
        sys.meta_path.remove(blocker)


def test_pyproject_keeps_blockchain_sdks_isolated_to_optional_hedera_extra() -> None:
    pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    core_deps = [dep.lower() for dep in data["project"]["dependencies"]]
    for forbidden in ("hiero-sdk-python", "web3", "hedera-agent-kit"):
        assert not any(dep.startswith(forbidden) for dep in core_deps), (
            f"Blockchain package '{forbidden}' must not be a core dependency"
        )

    optional = data["project"].get("optional-dependencies", {})
    assert "hedera" in optional
    hedera_deps = [dep.lower() for dep in optional["hedera"]]
    assert any(dep.startswith("hiero-sdk-python") for dep in hedera_deps)
    assert any(dep.startswith("web3") for dep in hedera_deps)
    assert not any(dep.startswith("hedera-agent-kit") for dep in hedera_deps)


def test_live_hedera_adapters_fail_with_install_hint_when_extra_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sentinel_desk.adapters.hedera import (
        execution,
        hcs_anchor,
        heartbeat,
        receipts,
        saucerswap,
    )
    from sentinel_desk.adapters.x402 import blocky402_client
    from tests.conftest import AGENT_ID, GUARDIAN_ID

    monkeypatch.setattr(receipts, "ResponseCode", None)
    with pytest.raises(InfrastructureUnavailableError, match="uv sync --extra hedera"):
        receipts.require_success(22, "ScheduleCreate")

    monkeypatch.setattr(hcs_anchor, "_HEDERA_SDK_AVAILABLE", False)
    with pytest.raises(InfrastructureUnavailableError, match="uv sync --extra hedera"):
        hcs_anchor.LiveTestnetHcsAnchorClient(
            network="testnet",
            topic_id="0.0.7000003",
            operator_account_id=AGENT_ID,
            operator_private_key="0x" + "11" * 32,
        )

    monkeypatch.setattr(saucerswap, "Web3", None)
    monkeypatch.setattr(saucerswap, "Account", None)
    with pytest.raises(InfrastructureUnavailableError, match="uv sync --extra hedera"):
        saucerswap.entity_id_to_evm_address("0.0.19264")
    with pytest.raises(InfrastructureUnavailableError, match="uv sync --extra hedera"):
        saucerswap.SaucerSwapV1SwapClient(
            network="testnet",
            rpc_url="https://rpc.invalid",
            agent_private_key_hex="0x" + "11" * 32,
        )

    monkeypatch.setattr(execution, "_HEDERA_SDK_AVAILABLE", False)
    with pytest.raises(InfrastructureUnavailableError, match="uv sync --extra hedera"):
        execution.LiveHederaDeFiExecutionAdapter(
            network="testnet",
            rpc_url="https://rpc.invalid",
            agent_account_id=AGENT_ID,
            agent_private_key="0x" + "11" * 32,
            guardian_account_id=GUARDIAN_ID,
            guardian_private_key="0x" + "22" * 32,
        )

    monkeypatch.setattr(heartbeat, "_HEDERA_SDK_AVAILABLE", False)
    sched = heartbeat.LiveHederaHeartbeatScheduler(
        topic_id="0.0.7000003",
        agent_account_id=AGENT_ID,
        agent_private_key="0x" + "11" * 32,
        agent_uaid="uaid:test",
        mirror_base_url="https://mirror.invalid",
    )
    with pytest.raises(InfrastructureUnavailableError, match="uv sync --extra hedera"):
        sched._schedule_sync(1, FIXED_NOW, FIXED_NOW)

    monkeypatch.setattr(blocky402_client, "_HEDERA_X402_SDK_AVAILABLE", False)
    with pytest.raises(InfrastructureUnavailableError, match="uv sync --extra hedera"):
        blocky402_client.build_partial_signed_hedera_x402_tx_b64(
            payer_account_id=AGENT_ID,
            payer_private_key="0x" + "11" * 32,
            pay_to_account_id=GUARDIAN_ID,
            fee_payer_account_id=GUARDIAN_ID,
            amount_tinybars=1_000_000,
        )
