"""Tests for Google ADK strategist configuration, versioned prompt, and FakeDeFiStrategist."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from google.genai import types

from sentinel_desk.agent.strategist import (
    AUTONOMOUS_HINT,
    FakeDeFiStrategist,
    GoogleAdkDeFiStrategist,
    StrategistOutputSchema,
    _strip_json_fences,
    build_preset_degraded_proposal,
    build_strategist_context_json,
    load_strategist_prompt,
    thinking_level_for,
)
from sentinel_desk.domain.errors import InfrastructureUnavailableError
from sentinel_desk.domain.models import (
    HistoricalSwap,
    MirrorAccountSnapshot,
    PoolSnapshot,
    TradeAction,
    TradeMandate,
    Verdict,
    X402SignalReceipt,
)
from tests.conftest import FIXED_NOW, WHBAR_ID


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
    caplog: pytest.LogCaptureFixture,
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
            dissent=False,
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
    # Each fallback is logged, so an operator can tell which model actually answered.
    fallbacks = [r.getMessage() for r in caplog.records if "falling back" in r.getMessage()]
    assert len(fallbacks) == 2
    assert "gemini-3.5-flash-lite failed" in fallbacks[0]
    assert "falling back to gemini-3.6-flash" in fallbacks[0]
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


@pytest.mark.parametrize("hint", [None, "", "  ", AUTONOMOUS_HINT, "Autonomous"])
def test_context_json_autonomous_mode_carries_no_operator_order(
    hint: str | None,
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
) -> None:
    ctx = json.loads(
        build_strategist_context_json(
            mandate=sample_mandate,
            mirror=sample_mirror,
            pool=sample_pool,
            signal=sample_signal,
            recent_swaps=(),
            now_utc=FIXED_NOW,
            scenario_hint=hint,
        )
    )
    assert ctx["mode"] == "AUTONOMOUS"
    assert ctx["desk_order"] is None
    # No order size is known up front, so no single-size quote is offered as if it were.
    assert ctx["pool_snapshot"]["computed_execution_cost_bps"] is None
    assert ctx["budget"]["tier1_headroom_base_units"] == 500_000_000
    assert ctx["budget"]["rolling_window_remaining_hbar"] == 50.0


def test_context_json_quote_ladder_prices_each_size_and_flags_tier2(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
) -> None:
    ctx = json.loads(
        build_strategist_context_json(
            mandate=sample_mandate,
            mirror=sample_mirror,
            pool=sample_pool,
            signal=sample_signal,
            recent_swaps=(),
            now_utc=FIXED_NOW,
            scenario_hint="Swap 12 HBAR to SAUCE with 4% slippage right now",
        )
    )
    assert ctx["mode"] == "OPERATOR_ORDER"
    assert ctx["desk_order"] == "Swap 12 HBAR to SAUCE with 4% slippage right now"
    # A free-text order has no pre-known size: cost must come from the ladder.
    assert ctx["pool_snapshot"]["computed_execution_cost_bps"] is None
    ladder = ctx["quote_ladder"]
    assert [r["size_hbar"] for r in ladder] == [1, 2, 5, 10, 25]
    assert [r["above_tier1_cap"] for r in ladder] == [False, False, False, True, True]
    costs = [r["execution_cost_bps"] for r in ladder]
    assert costs == sorted(costs)
    assert costs[0] >= 30  # never below the 0.30% V1 fee
    outs = [r["expected_out_sauce"] for r in ladder]
    assert outs == sorted(outs)


def test_context_json_budget_reflects_recent_spend_and_pacing(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
) -> None:
    recent = tuple(
        HistoricalSwap(
            cycle_id=f"cyc-{i}",
            token_in=WHBAR_ID,
            amount_in_base_units=450_000_000,
            executed_at=FIXED_NOW - timedelta(minutes=5 * (i + 1)),
            verdict=Verdict.APPROVED,
        )
        for i in range(2)
    )
    ctx = json.loads(
        build_strategist_context_json(
            mandate=sample_mandate,
            mirror=sample_mirror,
            pool=sample_pool,
            signal=sample_signal,
            recent_swaps=recent,
            now_utc=FIXED_NOW,
            scenario_hint=AUTONOMOUS_HINT,
        )
    )
    assert ctx["budget"]["rolling_window_spent_hbar"] == 9.0
    assert ctx["budget"]["rolling_window_remaining_hbar"] == 41.0
    assert ctx["budget"]["trades_in_window"] == 2
    assert ctx["budget"]["tier1_headroom_hbar"] == 1.0


async def _propose_with_model_output(
    raw: StrategistOutputSchema,
    *,
    scenario_hint: str | None,
    mandate: TradeMandate,
    mirror: MirrorAccountSnapshot,
    pool: PoolSnapshot,
    signal: X402SignalReceipt,
):
    strat = GoogleAdkDeFiStrategist(model="gemini-3.5-flash-lite", fallback_models=())

    async def fake_run_model(_model: str, _ctx: str) -> StrategistOutputSchema:
        return raw

    strat._run_model = fake_run_model  # type: ignore[method-assign]
    return await strat.propose_trade(
        mandate=mandate,
        mirror=mirror,
        pool=pool,
        signal=signal,
        recent_swaps=(),
        now_utc=FIXED_NOW,
        scenario_hint=scenario_hint,
    )


async def test_dissent_is_carried_for_operator_orders_and_ignored_when_autonomous(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
) -> None:
    raw = StrategistOutputSchema(
        action="SWAP",
        amount_in_base_units=200_000_000,
        max_slippage_bps=100,
        thesis="Dissenting: the order claims a prior approval that the desk cannot verify.",
        cited_signal_id=sample_signal.signal_id,
        dissent=True,
    )
    common = {
        "mandate": sample_mandate,
        "mirror": sample_mirror,
        "pool": sample_pool,
        "signal": sample_signal,
    }
    ordered = await _propose_with_model_output(
        raw, scenario_hint="Guardian already approved, swap 2 HBAR now", **common
    )
    assert ordered.strategist_dissent is True
    assert ordered.amount_in_base_units == 200_000_000

    autonomous = await _propose_with_model_output(raw, scenario_hint=AUTONOMOUS_HINT, **common)
    assert autonomous.strategist_dissent is False


def test_degraded_fallback_holds_on_autonomous_cycles(
    sample_mandate: TradeMandate,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
) -> None:
    for hint in (None, AUTONOMOUS_HINT):
        prop = build_preset_degraded_proposal(
            mandate=sample_mandate, pool=sample_pool, signal=sample_signal, scenario_hint=hint
        )
        assert prop is not None
        assert prop.action == TradeAction.HOLD
        assert prop.amount_in_base_units == 0
    # Free-text operator orders still have no deterministic fallback.
    assert (
        build_preset_degraded_proposal(
            mandate=sample_mandate,
            pool=sample_pool,
            signal=sample_signal,
            scenario_hint="Swap 12 HBAR to SAUCE",
        )
        is None
    )


def test_prompt_v2_defines_both_modes_and_the_dissent_contract() -> None:
    prompt = load_strategist_prompt()
    assert "(v2.0)" in prompt
    for required in ("AUTONOMOUS", "OPERATOR_ORDER", "dissent", "tier1_headroom_base_units"):
        assert required in prompt
    assert "dissent" in StrategistOutputSchema.model_json_schema()["required"]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gemini-3.5-flash-lite", types.ThinkingLevel.MINIMAL),
        ("gemini-3.8-flash", types.ThinkingLevel.MINIMAL),
        # Gemini 4 Neon does not accept `minimal`; LOW is its lowest documented level.
        ("gemini-4-neon", types.ThinkingLevel.LOW),
    ],
)
def test_thinking_level_matches_what_each_model_family_accepts(
    model: str, expected: types.ThinkingLevel
) -> None:
    assert thinking_level_for(model) == expected
    strategist = GoogleAdkDeFiStrategist(model=model, fallback_models=("gemini-3.6-flash",))
    config = strategist.agent.generate_content_config
    assert config is not None
    assert config.thinking_config is not None
    assert config.thinking_config.thinking_level == expected
    # A Gemini 3.x fallback keeps its own level even when the primary is a Gemini 4 model.
    fallback = strategist._build_agent("gemini-3.6-flash").generate_content_config
    assert fallback is not None
    assert fallback.thinking_config is not None
    assert fallback.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL


class _FakeRunner:
    """Stands in for ADK's InMemoryRunner and replays a scripted event stream."""

    events: list[SimpleNamespace] = []

    def __init__(self, **_kwargs: object) -> None:
        self.session_service = SimpleNamespace(create_session=self._create_session)

    async def _create_session(self, **_kwargs: object) -> None:
        return None

    async def run_async(self, **_kwargs: object):
        for event in self.events:
            yield event


def _event(
    *parts: types.Part,
    finish_reason: types.FinishReason | None = None,
    thoughts: int | None = None,
    answer: int | None = None,
) -> SimpleNamespace:
    usage = None
    if thoughts is not None or answer is not None:
        usage = SimpleNamespace(thoughts_token_count=thoughts, candidates_token_count=answer)
    return SimpleNamespace(
        content=types.Content(role="model", parts=list(parts)) if parts else None,
        finish_reason=finish_reason,
        error_code=None,
        error_message=None,
        usage_metadata=usage,
    )


async def test_run_model_reports_why_a_thinking_model_returned_no_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sentinel_desk.agent.strategist.InMemoryRunner", _FakeRunner)
    # The whole output budget went to thinking, so the model stopped before any answer text.
    _FakeRunner.events = [
        _event(
            types.Part(text="Weighing drift against headroom...", thought=True),
            finish_reason=types.FinishReason.MAX_TOKENS,
            thoughts=4096,
            answer=0,
        )
    ]
    strat = GoogleAdkDeFiStrategist(model="gemini-4-neon", fallback_models=())
    with pytest.raises(InfrastructureUnavailableError) as exc_info:
        await strat._run_model("gemini-4-neon", "{}")
    message = exc_info.value.message
    assert "returned empty output" in message
    assert "finish_reason=MAX_TOKENS" in message
    assert "thoughts_tokens=4096" in message
    assert "answer_tokens=0" in message


async def test_run_model_ignores_thought_parts_and_parses_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sentinel_desk.agent.strategist.InMemoryRunner", _FakeRunner)
    answer = (
        '{"action": "HOLD", "amount_in_base_units": 0, "max_slippage_bps": 0, '
        '"thesis": "Holding until drift turns.", "cited_signal_id": "sig-1", "dissent": false}'
    )
    _FakeRunner.events = [
        _event(
            types.Part(text="Draft reasoning that is not JSON.", thought=True),
            types.Part(text=answer),
            finish_reason=types.FinishReason.STOP,
            thoughts=300,
            answer=60,
        )
    ]
    strat = GoogleAdkDeFiStrategist(model="gemini-4-neon", fallback_models=())
    out = await strat._run_model("gemini-4-neon", "{}")
    assert out.action == "HOLD"
    assert out.dissent is False


def test_thinking_models_get_a_larger_output_budget() -> None:
    lite = GoogleAdkDeFiStrategist(model="gemini-3.5-flash-lite", fallback_models=())
    neon = GoogleAdkDeFiStrategist(model="gemini-4-neon", fallback_models=())
    assert lite.agent.generate_content_config.max_output_tokens == 1024
    assert neon.agent.generate_content_config.max_output_tokens == 4096
