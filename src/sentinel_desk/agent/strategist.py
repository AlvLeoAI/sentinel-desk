"""Google ADK DeFi Strategist Agent (proposal-only, tools=[], include_contents='none')."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime
from pathlib import Path

from google.adk.agents import LlmAgent
from google.adk.runners import InMemoryRunner
from google.genai import types
from pydantic import BaseModel, Field

from sentinel_desk.domain.errors import InfrastructureUnavailableError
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

PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "defi_strategist.v1.md"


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


def load_strategist_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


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
    payload = {
        "now_utc": now_utc.isoformat(),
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
            "associated_tokens": sorted(mirror.associated_tokens),
        },
        "pool_snapshot": {
            "pool_id": pool.pool_id,
            "reserve_in_base_units": pool.reserve_in_base_units,
            "reserve_out_base_units": pool.reserve_out_base_units,
            "spot_price_scaled_1e8": pool.spot_price_scaled_1e8,
        },
        "x402_signal": {
            "signal_id": signal.signal_id,
            "regime": signal.regime.value,
            "volatility_bps": signal.volatility_bps,
            "recommended_bias": signal.recommended_bias,
            "summary": signal.summary,
        },
        "recent_swaps_count": len(recent_swaps),
        "recent_swaps_total_base_units": sum(s.amount_in_base_units for s in recent_swaps),
        "scenario_hint": scenario_hint,
    }
    return json.dumps(payload, sort_keys=True)


DEFAULT_FALLBACK_MODELS: tuple[str, ...] = ("gemini-3.6-flash", "gemini-3.8-flash")
TRANSIENT_ERROR_MARKERS: tuple[str, ...] = (
    "503",
    "429",
    "404",
    "UNAVAILABLE",
    "RESOURCE_EXHAUSTED",
    "NOT_FOUND",
    "high demand",
    "temporarily",
)


def _is_transient_llm_error(exc: Exception) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    msg = str(exc)
    return any(marker in msg for marker in TRANSIENT_ERROR_MARKERS)


class GoogleAdkDeFiStrategist:
    """Live Google ADK strategist invoking Gemini with strict output_schema and zero tools."""

    def __init__(
        self,
        *,
        model: str = "gemini-3.5-flash-lite",
        fallback_models: tuple[str, ...] = DEFAULT_FALLBACK_MODELS,
        timeout_seconds: float = 18.0,
        retry_delay_seconds: float = 0.5,
    ) -> None:
        self.model = model
        self.model_chain: tuple[str, ...] = (
            model,
            *(m for m in fallback_models if m != model),
        )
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
                max_output_tokens=512,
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
        async for event in runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=content,
        ):
            if event.content and event.content.parts:
                text_parts = [p.text for p in event.content.parts if p.text]
                if text_parts:
                    final_text = "".join(text_parts)
        if not final_text.strip():
            raise InfrastructureUnavailableError(
                f"Google ADK strategist ({model_name}) returned empty output.",
                dependency="llm_strategist",
            )
        return StrategistOutputSchema.model_validate_json(final_text)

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
                    if self.retry_delay_seconds > 0:
                        await asyncio.sleep(self.retry_delay_seconds)
                    continue
                raise
        raise InfrastructureUnavailableError(
            f"All pinned Gemini strategist models failed: {last_exc}",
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
            return TradeProposal(
                action=action,
                token_in=pool.token_in,
                token_out=pool.token_out,
                router_id=pool.router_id,
                amount_in_base_units=0 if action == TradeAction.HOLD else raw.amount_in_base_units,
                max_slippage_bps=0 if action == TradeAction.HOLD else raw.max_slippage_bps,
                thesis=raw.thesis,
                cited_signal_id=signal.signal_id,
            )
        except InfrastructureUnavailableError:
            raise
        except Exception as exc:
            raise InfrastructureUnavailableError(
                f"Google ADK strategist failure: {exc}",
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

        hint = (scenario_hint or "approved_dca").strip().lower()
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
