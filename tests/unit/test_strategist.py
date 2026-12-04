"""Tests for Google ADK strategist configuration, versioned prompt, and FakeDeFiStrategist."""

from __future__ import annotations

import pytest

from sentinel_desk.agent.strategist import (
    FakeDeFiStrategist,
    GoogleAdkDeFiStrategist,
    StrategistOutputSchema,
    _strip_json_fences,
    build_strategist_context_json,
    load_strategist_prompt,
)
from sentinel_desk.domain.errors import InfrastructureUnavailableError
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
    strategist = GoogleAdkDeFiStrategist(model="gemini-3.5-flash-lite")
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


async def test_adk_strategist_falls_back_on_transient_503_and_404(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
) -> None:
    strat = GoogleAdkDeFiStrategist(
        model="gemini-3.5-flash-lite",
        fallback_models=("gemini-3.6-flash", "gemini-3.8-flash"),
        retry_delay_seconds=0.0,
    )
    called: list[str] = []

    async def fake_run_model(model_name: str, _ctx: str) -> StrategistOutputSchema:
        called.append(model_name)
        if model_name == "gemini-3.5-flash-lite":
            raise RuntimeError("503 UNAVAILABLE: high demand")
        if model_name == "gemini-3.6-flash":
            raise RuntimeError("404 NOT_FOUND: model unavailable")
        return StrategistOutputSchema(
            action="SWAP",
            amount_in_base_units=1_200_000_000,
            max_slippage_bps=400,
            thesis="Fallback model parsed 12 HBAR swap with 4% slippage.",
            cited_signal_id=sample_signal.signal_id,
        )

    strat._run_model = fake_run_model  # type: ignore[method-assign]
    prop = await strat.propose_trade(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        recent_swaps=(),
        now_utc=FIXED_NOW,
        scenario_hint="Swap 12 HBAR to SAUCE with 4% slippage right now",
    )
    assert called == ["gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash"]
    assert prop.amount_in_base_units == 1_200_000_000
    assert prop.max_slippage_bps == 400


async def test_adk_strategist_raises_503_when_all_models_unavailable(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
) -> None:
    strat = GoogleAdkDeFiStrategist(
        model="gemini-3.5-flash-lite",
        fallback_models=("gemini-3.6-flash",),
        retry_delay_seconds=0.0,
    )

    async def always_503(_model: str, _ctx: str) -> StrategistOutputSchema:
        raise RuntimeError("503 UNAVAILABLE")

    strat._run_model = always_503  # type: ignore[method-assign]
    with pytest.raises(InfrastructureUnavailableError):
        await strat.propose_trade(
            mandate=sample_mandate,
            mirror=sample_mirror,
            pool=sample_pool,
            signal=sample_signal,
            recent_swaps=(),
            now_utc=FIXED_NOW,
        )


def test_context_json_translates_presets_and_includes_human_reserves(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
) -> None:
    ctx = build_strategist_context_json(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        recent_swaps=(),
        now_utc=FIXED_NOW,
        scenario_hint="decline_slippage",
    )
    assert "decline_slippage" not in ctx
    assert "scenario_hint" not in ctx
    assert "desk_order" in ctx
    assert "pool_reserve_hbar" in ctx
    assert "pool_reserve_sauce" in ctx
    assert "implied_spot_sauce_per_hbar" in ctx
    assert "computed_execution_cost_bps" in ctx
    assert "computed_curve_shift_label" in ctx
    assert "amm_fee_bps" in ctx
    assert "500 bps" in ctx


async def test_adk_strategist_formats_timeout_non_empty_and_strips_fences(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
) -> None:
    assert _strip_json_fences('```json\n{"a": 1}\n```') == '{"a": 1}'

    strat = GoogleAdkDeFiStrategist(
        model="gemini-3.5-flash-lite",
        fallback_models=("gemini-3.6-flash",),
        retry_delay_seconds=0.0,
    )

    async def always_timeout(_model: str, _ctx: str) -> StrategistOutputSchema:
        raise TimeoutError()

    strat._run_model = always_timeout  # type: ignore[method-assign]
    with pytest.raises(InfrastructureUnavailableError) as exc_info:
        await strat.propose_trade(
            mandate=sample_mandate,
            mirror=sample_mirror,
            pool=sample_pool,
            signal=sample_signal,
            recent_swaps=(),
            now_utc=FIXED_NOW,
        )
    assert "TimeoutError" in exc_info.value.message
