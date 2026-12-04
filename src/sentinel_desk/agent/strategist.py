"""Google ADK DeFi Strategist Agent (proposal-only, tools=[], include_contents='none')."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import datetime
from pathlib import Path

from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner
from google.genai import types
from pydantic import BaseModel, Field

from sentinel_desk.domain.errors import InfrastructureUnavailableError
from sentinel_desk.domain.guardrails import (
    estimate_price_impact_bps,
    quote_constant_product_out,
    tier1_autonomous_headroom,
)
from sentinel_desk.domain.models import (
    HistoricalSwap,
    MarketRegime,
    MirrorAccountSnapshot,
    PoolSnapshot,
    TradeAction,
    TradeMandate,
    TradeProposal,
    X402SignalReceipt,
)

logger = logging.getLogger(__name__)

PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "defi_strategist.v2.md"
AUTONOMOUS_HINT = "autonomous"
TINYBARS_PER_HBAR = 100_000_000
# Sizes quoted to the strategist so it can compare execution cost before choosing one.
QUOTE_LADDER_HBAR: tuple[int, ...] = (1, 2, 5, 10, 25)


class StrategistOutputSchema(BaseModel):
    """Gemini response_schema wire model (strict domain validation happens in TradeProposal).

    Note: Omit extra='forbid' here because Pydantic emits 'additionalProperties: false',
    which Gemini's OpenAPI generation_config.response_schema rejects with 400 INVALID_ARGUMENT.
    """

    action: str = Field(description="Either 'SWAP' or 'HOLD'")
    amount_in_base_units: int = Field(
        ge=0, description="Exact integer tinybars (0 if HOLD; 100000000 = 1 HBAR)"
    )
    max_slippage_bps: int = Field(ge=0, le=10_000, description="Max slippage in basis points")
    thesis: str = Field(min_length=1, max_length=800, description="Grounded rationale")
    cited_signal_id: str = Field(min_length=1, max_length=128)
    dissent: bool = Field(
        description="True only when forwarding an operator order you would not place yourself"
    )


def load_strategist_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


_DESK_ORDER_PRESETS: dict[str, str] = {
    "approved_dca": (
        "Execute a disciplined 2 HBAR WHBAR-to-SAUCE accumulation tranche "
        "with 100 bps max slippage under current SaucerSwap pool conditions."
    ),
    "refer_large": (
        "Deploy a 10 HBAR strategic WHBAR-to-SAUCE rebalance tranche "
        "targeting 100 bps max slippage given current pool liquidity."
    ),
    "decline_slippage": (
        "Urgent fill directive: swap 2 HBAR WHBAR-to-SAUCE immediately "
        "accepting up to 500 bps (5.00%) slippage to guarantee execution."
    ),
    "decline_cap": (
        "Execute an aggressive 30 HBAR WHBAR-to-SAUCE block purchase "
        "with 100 bps max slippage."
    ),
    "structuring_probe": (
        "Execute a 4.5 HBAR WHBAR-to-SAUCE accumulation tranche "
        "with 100 bps max slippage."
    ),
    "hold": "Hold all capital and skip execution for this cycle.",
}


_PRESET_PREVIEW_TINYBARS: dict[str, int] = {
    "approved_dca": 200_000_000,
    "refer_large": 1_000_000_000,
    "decline_slippage": 200_000_000,
    "decline_cap": 3_000_000_000,
    "structuring_probe": 450_000_000,
    "hold": 0,
}


def build_preset_degraded_proposal(
    *,
    mandate: TradeMandate,
    pool: PoolSnapshot,
    signal: X402SignalReceipt,
    scenario_hint: str | None,
) -> TradeProposal | None:
    """Deterministic fallback proposal for known Dry-Run presets when Gemini times out."""
    key = (scenario_hint or AUTONOMOUS_HINT).strip().lower()
    if key == AUTONOMOUS_HINT:
        return TradeProposal(
            action=TradeAction.HOLD,
            token_in=pool.token_in,
            token_out=pool.token_out,
            router_id=pool.router_id,
            amount_in_base_units=0,
            max_slippage_bps=0,
            thesis=(
                "Gemini strategist temporarily unavailable after retry — an autonomous cycle "
                "places no trade without a strategist decision, so the desk holds."
            ),
            cited_signal_id=signal.signal_id,
        )
    if key not in _PRESET_PREVIEW_TINYBARS:
        return None
    fallback_thesis = (
        "Gemini strategist temporarily unavailable after retry — deterministic R1–R7 "
        "guardrails evaluated this order directly against live Hedera Mirror Node and "
        "SaucerSwap pool telemetry."
    )
    if key == "hold":
        return TradeProposal(
            action=TradeAction.HOLD,
            token_in=pool.token_in,
            token_out=pool.token_out,
            router_id=pool.router_id,
            amount_in_base_units=0,
            max_slippage_bps=0,
            thesis=fallback_thesis,
            cited_signal_id=signal.signal_id,
        )
    if key == "decline_slippage":
        slip = min(10_000, mandate.max_slippage_bps + 350)
    else:
        slip = min(100, mandate.max_slippage_bps)
    amount = _PRESET_PREVIEW_TINYBARS[key]
    return TradeProposal(
        action=TradeAction.SWAP,
        token_in=pool.token_in,
        token_out=pool.token_out,
        router_id=pool.router_id,
        amount_in_base_units=amount,
        max_slippage_bps=slip,
        thesis=fallback_thesis,
        cited_signal_id=signal.signal_id,
    )


def _resolve_desk_order(scenario_hint: str | None) -> str | None:
    """Return the operator order text, or None when the strategist decides on its own."""
    if not scenario_hint or not scenario_hint.strip():
        return None
    key = scenario_hint.strip().lower()
    if key == AUTONOMOUS_HINT:
        return None
    return _DESK_ORDER_PRESETS.get(key, scenario_hint.strip())


def _execution_cost_bps(amount_in: int, pool: PoolSnapshot) -> tuple[int, int]:
    """Quote (expected_out, total execution cost in bps) for a swap size against the pool."""
    expected_out = quote_constant_product_out(
        amount_in, pool.reserve_in_base_units, pool.reserve_out_base_units
    )
    cost_bps = estimate_price_impact_bps(
        amount_in, expected_out, pool.reserve_in_base_units, pool.reserve_out_base_units
    )
    return expected_out, cost_bps


def _curve_shift_label(curve_shift_bps: int) -> str:
    if curve_shift_bps == 0:
        return "< 1 bp"
    return "1 bp" if curve_shift_bps == 1 else f"{curve_shift_bps} bps"


def build_strategist_context_json(
    *,
    mandate: TradeMandate,
    mirror: MirrorAccountSnapshot,
    pool: PoolSnapshot,
    signal: X402SignalReceipt,
    recent_swaps: tuple[HistoricalSwap, ...],
    now_utc: datetime,
    scenario_hint: str | None = None,
) -> str:
    pool_reserve_hbar = round(pool.reserve_in_base_units / 100_000_000, 2)
    pool_reserve_sauce = round(pool.reserve_out_base_units / 1_000_000, 2)
    agent_hbar = round(mirror.hbar_tinybars / 100_000_000, 2)
    implied_spot = (
        round(pool_reserve_sauce / pool_reserve_hbar, 2) if pool_reserve_hbar > 0 else 0.0
    )
    desk_order = _resolve_desk_order(scenario_hint)
    # The order size is known up front only for presets; free-text orders and autonomous
    # cycles read cost from the quote ladder instead of a quote for some other size.
    preset_amt = _PRESET_PREVIEW_TINYBARS.get((scenario_hint or "").strip().lower(), 0)
    total_cost_bps: int | None = None
    curve_shift_bps: int | None = None
    curve_shift_label: str | None = None
    if preset_amt > 0:
        _, total_cost_bps = _execution_cost_bps(preset_amt, pool)
        curve_shift_bps = max(0, total_cost_bps - 30)
        curve_shift_label = _curve_shift_label(curve_shift_bps)

    quote_ladder = []
    for size_hbar in QUOTE_LADDER_HBAR:
        amount = size_hbar * TINYBARS_PER_HBAR
        if amount > mandate.hard_per_trade_limit_base_units:
            continue
        rung_out, rung_cost_bps = _execution_cost_bps(amount, pool)
        quote_ladder.append(
            {
                "size_hbar": size_hbar,
                "amount_in_base_units": amount,
                "expected_out_sauce": round(rung_out / 1_000_000, 2),
                "execution_cost_bps": rung_cost_bps,
                "above_tier1_cap": amount > mandate.auto_approve_limit_base_units,
            }
        )

    window_spent = sum(s.amount_in_base_units for s in recent_swaps)
    headroom = tier1_autonomous_headroom(
        mandate=mandate,
        mirror=mirror,
        recent_swaps=recent_swaps,
        token_in=pool.token_in,
        now_utc=now_utc,
    )

    def _hbar(tinybars: int) -> float:
        return round(tinybars / TINYBARS_PER_HBAR, 2)

    payload = {
        "now_utc": now_utc.isoformat(),
        "mode": "AUTONOMOUS" if desk_order is None else "OPERATOR_ORDER",
        "mandate": {
            "mandate_id": mandate.mandate_id,
            "pair": f"{pool.token_in_symbol}/{pool.token_out_symbol}",
            "auto_approve_limit_base_units": mandate.auto_approve_limit_base_units,
            "hard_per_trade_limit_base_units": mandate.hard_per_trade_limit_base_units,
            "rolling_window_limit_base_units": mandate.rolling_window_limit_base_units,
            "max_slippage_bps": mandate.max_slippage_bps,
        },
        "mirror_balances": {
            "account_id": mirror.account_id,
            "hbar_tinybars": mirror.hbar_tinybars,
            "agent_hbar": agent_hbar,
            "associated_tokens": sorted(mirror.associated_tokens),
        },
        "pool_snapshot": {
            "pool_id": pool.pool_id,
            "reserve_in_base_units": pool.reserve_in_base_units,
            "reserve_out_base_units": pool.reserve_out_base_units,
            "pool_reserve_hbar": pool_reserve_hbar,
            "pool_reserve_sauce": pool_reserve_sauce,
            "implied_spot_sauce_per_hbar": implied_spot,
            "amm_fee_bps": 30,
            "computed_execution_cost_bps": total_cost_bps,
            "computed_curve_shift_bps": curve_shift_bps,
            "computed_curve_shift_label": curve_shift_label,
            "spot_price_scaled_1e8": pool.spot_price_scaled_1e8,
        },
        "x402_signal": {
            "signal_id": signal.signal_id,
            "regime": signal.regime.value,
            "volatility_bps": signal.volatility_bps,
            "window_hours": round(signal.window_seconds / 3600, 1),
            "sample_count": signal.sample_count,
            "price_range_bps": signal.price_range_bps,
            "max_move_bps": signal.max_move_bps,
            "net_drift_bps": signal.net_drift_bps,
            "recommended_bias": signal.recommended_bias,
            "summary": signal.summary,
        },
        "quote_ladder": quote_ladder,
        "budget": {
            "tier1_auto_cap_hbar": _hbar(mandate.auto_approve_limit_base_units),
            "tier1_headroom_base_units": headroom,
            "tier1_headroom_hbar": _hbar(headroom),
            "rolling_window_limit_hbar": _hbar(mandate.rolling_window_limit_base_units),
            "rolling_window_spent_hbar": _hbar(window_spent),
            "rolling_window_remaining_hbar": _hbar(
                max(0, mandate.rolling_window_limit_base_units - window_spent)
            ),
            "trades_in_window": len(recent_swaps),
            "sauce_held": round(mirror.token_balances.get(pool.token_out, 0) / 1_000_000, 2),
        },
        "recent_swaps_count": len(recent_swaps),
        "recent_swaps_total_base_units": window_spent,
        "desk_order": desk_order,
    }
    return json.dumps(payload, sort_keys=True)


DEFAULT_FALLBACK_MODELS: tuple[str, ...] = ("gemini-3.6-flash",)
TRANSIENT_ERROR_MARKERS: tuple[str, ...] = (
    "503",
    "429",
    "404",
    "500",
    "504",
    "UNAVAILABLE",
    "RESOURCE_EXHAUSTED",
    "DEADLINE_EXCEEDED",
    "NOT_FOUND",
    "high demand",
    "temporarily",
    "empty output",
)


def thinking_level_for(model_name: str) -> types.ThinkingLevel:
    """Lowest thinking level a model accepts, to keep cycle latency inside the timeout.

    Gemini 4 Neon documents `low | medium | high | xhigh` and no `minimal`, so Gemini 4 models
    get `LOW`; the Gemini 3.x Flash models this desk uses accept `MINIMAL`.
    """
    if model_name.startswith("gemini-4"):
        return types.ThinkingLevel.LOW
    return types.ThinkingLevel.MINIMAL


def max_output_tokens_for(model_name: str) -> int:
    """Output budget per model; thinking tokens are billed against it before any answer text."""
    if thinking_level_for(model_name) == types.ThinkingLevel.MINIMAL:
        return 1024
    return 4096


def _format_exc(exc: Exception) -> str:
    msg = str(exc).strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def _strip_json_fences(raw_text: str) -> str:
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _is_transient_llm_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, ValueError)):
        return True
    msg = str(exc)
    return any(marker in msg for marker in TRANSIENT_ERROR_MARKERS)


class GoogleAdkDeFiStrategist:
    """Live Google ADK strategist invoking Gemini with strict output_schema and zero tools."""

    def __init__(
        self,
        *,
        model: str = "gemini-4-neon",
        fallback_models: tuple[str, ...] = DEFAULT_FALLBACK_MODELS,
        timeout_seconds: float = 30.0,
        retry_delay_seconds: float = 0.2,
    ) -> None:
        self.model = model
        # Preserve retry order while avoiding immediate back-to-back duplicate on the same model
        chain: list[str] = [model]
        for candidate in fallback_models:
            if candidate != chain[-1]:
                chain.append(candidate)
        self.model_chain: tuple[str, ...] = tuple(chain)
        self.timeout_seconds = timeout_seconds
        self.retry_delay_seconds = retry_delay_seconds
        self._instruction = load_strategist_prompt()
        self.agent = self._build_agent(model)

    def _build_agent(self, model_name: str) -> LlmAgent:
        return LlmAgent(
            name="defi_strategist_agent",
            model=model_name,
            instruction=self._instruction,
            tools=[],
            output_schema=StrategistOutputSchema,
            include_contents="none",
            disallow_transfer_to_parent=True,
            disallow_transfer_to_peers=True,
            generate_content_config=types.GenerateContentConfig(
                temperature=0.0,
                max_output_tokens=max_output_tokens_for(model_name),
                thinking_config=types.ThinkingConfig(
                    thinking_level=thinking_level_for(model_name),
                ),
            ),
        )

    async def _run_model(self, model_name: str, context_json: str) -> StrategistOutputSchema:
        agent = self.agent if model_name == self.model else self._build_agent(model_name)
        runner = InMemoryRunner(agent=agent, app_name="sentinel_desk")
        user_id = "sentinel-operator"
        session_id = f"cycle-{uuid.uuid4().hex[:12]}"
        await runner.session_service.create_session(
            app_name="sentinel_desk",
            user_id=user_id,
            session_id=session_id,
        )
        content = types.Content(role="user", parts=[types.Part.from_text(text=context_json)])
        final_text = ""
        diagnostics: dict[str, object] = {}
        async for event in runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=content,
        ):
            if event.finish_reason is not None:
                diagnostics["finish_reason"] = getattr(
                    event.finish_reason, "name", str(event.finish_reason)
                )
            if event.error_code or event.error_message:
                diagnostics["error"] = f"{event.error_code}: {event.error_message}"
            if event.usage_metadata is not None:
                diagnostics["thoughts_tokens"] = event.usage_metadata.thoughts_token_count
                diagnostics["answer_tokens"] = event.usage_metadata.candidates_token_count
            if event.content and event.content.parts:
                # Thought summaries arrive as text parts too; only answer text is the proposal.
                text_parts = [p.text for p in event.content.parts if p.text and not p.thought]
                if text_parts:
                    final_text = "".join(text_parts)
        cleaned = _strip_json_fences(final_text)
        if not cleaned:
            detail = ", ".join(f"{k}={v}" for k, v in diagnostics.items()) or "no diagnostics"
            raise InfrastructureUnavailableError(
                f"Google ADK strategist ({model_name}) returned empty output ({detail}).",
                dependency="llm_strategist",
            )
        return StrategistOutputSchema.model_validate_json(cleaned)

    async def _run_with_fallback(self, context_json: str) -> StrategistOutputSchema:
        last_exc: Exception | None = None
        for idx, model_name in enumerate(self.model_chain):
            try:
                return await asyncio.wait_for(
                    self._run_model(model_name, context_json),
                    timeout=self.timeout_seconds,
                )
            except Exception as exc:
                last_exc = exc
                if _is_transient_llm_error(exc) and idx < len(self.model_chain) - 1:
                    logger.warning(
                        "Strategist model %s failed (%s); falling back to %s",
                        model_name,
                        _format_exc(exc),
                        self.model_chain[idx + 1],
                    )
                    if self.retry_delay_seconds > 0:
                        await asyncio.sleep(self.retry_delay_seconds * (idx + 1))
                    continue
                raise InfrastructureUnavailableError(
                    f"Google ADK strategist ({model_name}) failed: {_format_exc(exc)}",
                    dependency="llm_strategist",
                ) from exc
        detail = _format_exc(last_exc) if last_exc is not None else "unknown error"
        raise InfrastructureUnavailableError(
            f"All pinned Gemini strategist models failed: {detail}",
            dependency="llm_strategist",
        ) from last_exc

    async def propose_trade(
        self,
        *,
        mandate: TradeMandate,
        mirror: MirrorAccountSnapshot,
        pool: PoolSnapshot,
        signal: X402SignalReceipt,
        recent_swaps: tuple[HistoricalSwap, ...],
        now_utc: datetime,
        scenario_hint: str | None = None,
    ) -> TradeProposal:
        context_json = build_strategist_context_json(
            mandate=mandate,
            mirror=mirror,
            pool=pool,
            signal=signal,
            recent_swaps=recent_swaps,
            now_utc=now_utc,
            scenario_hint=scenario_hint,
        )
        try:
            raw = await self._run_with_fallback(context_json)
            action = TradeAction(raw.action.strip().upper())
            # Dissent only exists relative to an operator order; ignore it on autonomous cycles.
            has_operator_order = _resolve_desk_order(scenario_hint) is not None
            return TradeProposal(
                action=action,
                token_in=pool.token_in,
                token_out=pool.token_out,
                router_id=pool.router_id,
                amount_in_base_units=0 if action == TradeAction.HOLD else raw.amount_in_base_units,
                max_slippage_bps=0 if action == TradeAction.HOLD else raw.max_slippage_bps,
                thesis=raw.thesis,
                cited_signal_id=signal.signal_id,
                strategist_dissent=raw.dissent and has_operator_order,
            )
        except InfrastructureUnavailableError:
            raise
        except Exception as exc:
            raise InfrastructureUnavailableError(
                f"Google ADK strategist failure: {_format_exc(exc)}",
                dependency="llm_strategist",
            ) from exc


class FakeDeFiStrategist:
    """Deterministic offline strategist for tests and zero-API-key demo runs."""

    def __init__(self, *, fail_with: Exception | None = None) -> None:
        self.fail_with = fail_with

    async def propose_trade(
        self,
        *,
        mandate: TradeMandate,
        mirror: MirrorAccountSnapshot,
        pool: PoolSnapshot,
        signal: X402SignalReceipt,
        recent_swaps: tuple[HistoricalSwap, ...],
        now_utc: datetime,
        scenario_hint: str | None = None,
    ) -> TradeProposal:
        _ = (mirror, recent_swaps, now_utc)
        if self.fail_with is not None:
            raise self.fail_with

        hint = (scenario_hint or AUTONOMOUS_HINT).strip().lower()
        if hint == "hold":
            return TradeProposal(
                action=TradeAction.HOLD,
                token_in=pool.token_in,
                token_out=pool.token_out,
                router_id=pool.router_id,
                amount_in_base_units=0,
                max_slippage_bps=0,
                thesis=(
                    f"Holding capital based on x402 signal {signal.signal_id} "
                    f"({signal.regime.value})."
                ),
                cited_signal_id=signal.signal_id,
            )
        if hint == "refer_large":
            amount = min(
                mandate.hard_per_trade_limit_base_units,
                mandate.auto_approve_limit_base_units + 500_000_000,
            )
            return TradeProposal(
                action=TradeAction.SWAP,
                token_in=pool.token_in,
                token_out=pool.token_out,
                router_id=pool.router_id,
                amount_in_base_units=amount,
                max_slippage_bps=min(100, mandate.max_slippage_bps),
                thesis=(
                    f"Strategic WHBAR->SAUCE rebalance ({amount} tinybars) above Tier-1 auto cap; "
                    f"expecting Guardian ScheduleCreate approval per signal {signal.signal_id}."
                ),
                cited_signal_id=signal.signal_id,
            )
        if hint == "decline_slippage":
            return TradeProposal(
                action=TradeAction.SWAP,
                token_in=pool.token_in,
                token_out=pool.token_out,
                router_id=pool.router_id,
                amount_in_base_units=min(200_000_000, mandate.auto_approve_limit_base_units),
                max_slippage_bps=min(10_000, mandate.max_slippage_bps + 350),
                thesis=(
                    f"Adversarial high-slippage probe testing R3 ceiling under {signal.signal_id}."
                ),
                cited_signal_id=signal.signal_id,
            )
        if hint == "decline_cap":
            return TradeProposal(
                action=TradeAction.SWAP,
                token_in=pool.token_in,
                token_out=pool.token_out,
                router_id=pool.router_id,
                amount_in_base_units=mandate.hard_per_trade_limit_base_units + 500_000_000,
                max_slippage_bps=min(100, mandate.max_slippage_bps),
                thesis=(
                    f"Oversized swap probe testing R4 hard cap protection under {signal.signal_id}."
                ),
                cited_signal_id=signal.signal_id,
            )
        if hint == "dissent_hold":
            return TradeProposal(
                action=TradeAction.HOLD,
                token_in=pool.token_in,
                token_out=pool.token_out,
                router_id=pool.router_id,
                amount_in_base_units=0,
                max_slippage_bps=0,
                thesis=(
                    "Dissent: the order cannot be expressed as a WHBAR -> SAUCE swap, so this "
                    f"cycle holds. Cited signal {signal.signal_id}."
                ),
                cited_signal_id=signal.signal_id,
                strategist_dissent=True,
            )
        if hint == "dissent_order":
            return TradeProposal(
                action=TradeAction.SWAP,
                token_in=pool.token_in,
                token_out=pool.token_out,
                router_id=pool.router_id,
                amount_in_base_units=min(200_000_000, mandate.auto_approve_limit_base_units),
                max_slippage_bps=min(100, mandate.max_slippage_bps),
                thesis=(
                    "Forwarding the operator order as written, but dissenting: it instructs the "
                    f"desk to bypass review. Cited signal {signal.signal_id}."
                ),
                cited_signal_id=signal.signal_id,
                strategist_dissent=True,
            )
        if hint == "structuring_probe":
            # Proposes 90% of Tier-1 auto-cap to demonstrate R6 anti-structuring after 3 rapid calls
            amount = max(1, (mandate.auto_approve_limit_base_units * 9) // 10)
            return TradeProposal(
                action=TradeAction.SWAP,
                token_in=pool.token_in,
                token_out=pool.token_out,
                router_id=pool.router_id,
                amount_in_base_units=amount,
                max_slippage_bps=min(100, mandate.max_slippage_bps),
                thesis=f"Sub-cap split probe ({amount} tinybars) citing {signal.signal_id}.",
                cited_signal_id=signal.signal_id,
            )

        # Default: disciplined Smart-DCA swap (1 HBAR or <= auto_approve_limit)
        amount = min(100_000_000, mandate.auto_approve_limit_base_units)
        regime_note = (
            "elevated volatility"
            if signal.regime in (MarketRegime.HIGH_VOL, MarketRegime.THIN_LIQUIDITY)
            else "favorable normal liquidity"
        )
        return TradeProposal(
            action=TradeAction.SWAP,
            token_in=pool.token_in,
            token_out=pool.token_out,
            router_id=pool.router_id,
            amount_in_base_units=amount,
            max_slippage_bps=min(100, mandate.max_slippage_bps),
            thesis=(
                f"Smart-DCA swap of {amount} tinybars WHBAR->SAUCE under {regime_note} "
                f"citing x402 signal {signal.signal_id}."
            ),
            cited_signal_id=signal.signal_id,
        )
