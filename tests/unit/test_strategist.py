"""Tests for Google ADK strategist configuration, versioned prompt, and FakeDeFiStrategist."""

from __future__ import annotations

from sentinel_desk.agent.strategist import (
    FakeDeFiStrategist,
    GoogleAdkDeFiStrategist,
    StrategistOutputSchema,
    load_strategist_prompt,
)
from sentinel_desk.domain.models import (
    MirrorAccountSnapshot,
    PoolSnapshot,
    TradeAction,
    TradeMandate,
    X402SignalReceipt,
)
from tests.conftest import FIXED_NOW


def test_adk_strategist_enforces_zero_tools_and_no_history() -> None:
    prompt = load_strategist_prompt()
    assert "SentinelDesk" in prompt
    schema = StrategistOutputSchema.model_json_schema()
    assert "additionalProperties" not in schema
    strategist = GoogleAdkDeFiStrategist(model="gemini-2.5-flash")
    assert strategist.agent.tools == []
    assert strategist.agent.include_contents == "none"
    assert strategist.agent.disallow_transfer_to_parent is True
    assert strategist.agent.disallow_transfer_to_peers is True


async def test_fake_strategist_produces_valid_proposals_for_all_scenarios(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
) -> None:
    strategist = FakeDeFiStrategist()

    dca = await strategist.propose_trade(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        recent_swaps=(),
        now_utc=FIXED_NOW,
        scenario_hint="approved_dca",
    )
    assert dca.action == TradeAction.SWAP
    assert dca.amount_in_base_units <= sample_mandate.auto_approve_limit_base_units

    large = await strategist.propose_trade(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        recent_swaps=(),
        now_utc=FIXED_NOW,
        scenario_hint="refer_large",
    )
    assert large.amount_in_base_units > sample_mandate.auto_approve_limit_base_units

    hold = await strategist.propose_trade(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        recent_swaps=(),
        now_utc=FIXED_NOW,
        scenario_hint="hold",
    )
    assert hold.action == TradeAction.HOLD
    assert hold.amount_in_base_units == 0
