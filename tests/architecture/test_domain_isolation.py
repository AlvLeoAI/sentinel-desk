"""AST and runtime sys.meta_path isolation tests enforcing a pure domain core."""

from __future__ import annotations

import ast
import importlib
import sys
from importlib.abc import MetaPathFinder
from pathlib import Path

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
