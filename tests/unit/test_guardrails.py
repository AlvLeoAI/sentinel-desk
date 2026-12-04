"""Deterministic guardrail matrix (R1-R7), exact integer math, and reproducibility tests."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError

from sentinel_desk.domain.guardrails import (
    compute_min_amount_out,
    evaluate_trade_proposal,
    quote_constant_product_out,
    tier1_autonomous_headroom,
)
from sentinel_desk.domain.models import (
    HistoricalSwap,
    MarketRegime,
    MirrorAccountSnapshot,
    PoolSnapshot,
    RuleId,
    TradeAction,
    TradeMandate,
    TradeProposal,
    Verdict,
    X402SignalReceipt,
    canonical_json,
)
from tests.conftest import FIXED_NOW, ROUTER_ID, SAUCE_ID, WHBAR_ID


def test_clean_tier1_swap_approved_and_byte_identical(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    results = [
        evaluate_trade_proposal(
            mandate=sample_mandate,
            mirror=sample_mirror,
            pool=sample_pool,
            signal=sample_signal,
            proposal=sample_proposal,
            recent_swaps=(),
            now_utc=FIXED_NOW,
        )
        for _ in range(3)
    ]
    first = results[0]
    assert first.verdict == Verdict.APPROVED
    assert first.findings == ()
    assert first.is_hold is False
    expected = quote_constant_product_out(
        sample_proposal.amount_in_base_units,
        sample_pool.reserve_in_base_units,
        sample_pool.reserve_out_base_units,
    )
    assert first.expected_amount_out_base_units == expected
    assert first.min_amount_out_base_units == compute_min_amount_out(expected, 100)
    assert canonical_json(results[0]) == canonical_json(results[1]) == canonical_json(results[2])


def test_hold_proposal_approved_with_zero_output(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
) -> None:
    hold = TradeProposal(
        action=TradeAction.HOLD,
        token_in=WHBAR_ID,
        token_out=SAUCE_ID,
        router_id=ROUTER_ID,
        amount_in_base_units=0,
        max_slippage_bps=0,
        thesis="Waiting for better liquidity conditions.",
        cited_signal_id=sample_signal.signal_id,
    )
    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        proposal=hold,
        recent_swaps=(),
        now_utc=FIXED_NOW,
    )
    assert decision.verdict == Verdict.APPROVED
    assert decision.is_hold is True
    assert decision.expected_amount_out_base_units == 0


def test_r1_revoked_or_expired_mandate_declines(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    revoked = sample_mandate.model_copy(update={"revoked": True})
    decision = evaluate_trade_proposal(
        mandate=revoked,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        proposal=sample_proposal,
        recent_swaps=(),
        now_utc=FIXED_NOW,
    )
    assert decision.verdict == Verdict.DECLINED
    assert any(f.rule_id == RuleId.R1_MANDATE_ACTIVE for f in decision.findings)


def test_r2_unassociated_token_or_unlisted_pair_declines(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    missing_assoc = sample_mirror.model_copy(update={"associated_tokens": frozenset({WHBAR_ID})})
    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=missing_assoc,
        pool=sample_pool,
        signal=sample_signal,
        proposal=sample_proposal,
        recent_swaps=(),
        now_utc=FIXED_NOW,
    )
    assert decision.verdict == Verdict.DECLINED
    assert any(f.rule_id == RuleId.R2_PAIR_AND_ACCOUNT_READY for f in decision.findings)


def test_r3_slippage_breach_declines(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    excessive = sample_proposal.model_copy(update={"max_slippage_bps": 500})
    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        proposal=excessive,
        recent_swaps=(),
        now_utc=FIXED_NOW,
    )
    assert decision.verdict == Verdict.DECLINED
    assert any(f.rule_id == RuleId.R3_MAX_SLIPPAGE_EXCEEDED for f in decision.findings)


def test_r4_hard_per_trade_cap_declines_even_when_refer_also_fires(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    huge = sample_proposal.model_copy(update={"amount_in_base_units": 3_000_000_000})  # 30 HBAR
    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        proposal=huge,
        recent_swaps=(),
        now_utc=FIXED_NOW,
    )
    assert decision.verdict == Verdict.DECLINED
    rule_ids = {f.rule_id for f in decision.findings}
    assert RuleId.R4_HARD_PER_TRADE_CAP in rule_ids
    assert RuleId.R7_HITL_ESCALATION in rule_ids  # DECLINED takes precedence over REFER


def test_r5_rolling_window_cap_declines(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    history = (
        HistoricalSwap(
            cycle_id="c-1",
            token_in=WHBAR_ID,
            amount_in_base_units=2_500_000_000,
            executed_at=FIXED_NOW - timedelta(hours=2),
            verdict=Verdict.REFER,
        ),
        HistoricalSwap(
            cycle_id="c-2",
            token_in=WHBAR_ID,
            amount_in_base_units=2_400_000_000,
            executed_at=FIXED_NOW - timedelta(hours=1),
            verdict=Verdict.REFER,
        ),
    )
    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        proposal=sample_proposal,  # +2 HBAR -> 51 HBAR > 50 HBAR rolling cap
        recent_swaps=history,
        now_utc=FIXED_NOW,
    )
    assert decision.verdict == Verdict.DECLINED
    assert any(f.rule_id == RuleId.R5_ROLLING_WINDOW_CAP for f in decision.findings)


def test_r6_possible_structuring_declines_split_sub_cap_trades(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    # Three 4.5 HBAR trades (each below 5 HBAR auto cap) total 13.5 HBAR > 2x auto cap (10 HBAR)
    history = (
        HistoricalSwap(
            cycle_id="s-1",
            token_in=WHBAR_ID,
            amount_in_base_units=450_000_000,
            executed_at=FIXED_NOW - timedelta(minutes=20),
            verdict=Verdict.APPROVED,
        ),
        HistoricalSwap(
            cycle_id="s-2",
            token_in=WHBAR_ID,
            amount_in_base_units=450_000_000,
            executed_at=FIXED_NOW - timedelta(minutes=10),
            verdict=Verdict.APPROVED,
        ),
    )
    split_third = sample_proposal.model_copy(update={"amount_in_base_units": 450_000_000})
    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        proposal=split_third,
        recent_swaps=history,
        now_utc=FIXED_NOW,
    )
    assert decision.verdict == Verdict.DECLINED
    assert any(f.rule_id == RuleId.R6_POSSIBLE_STRUCTURING for f in decision.findings)


def test_r7_high_value_trade_refers_to_guardian_schedule(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    tier2 = sample_proposal.model_copy(update={"amount_in_base_units": 1_200_000_000})  # 12 HBAR
    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        proposal=tier2,
        recent_swaps=(),
        now_utc=FIXED_NOW,
    )
    assert decision.verdict == Verdict.REFER
    assert len(decision.findings) == 1
    assert decision.findings[0].rule_id == RuleId.R7_HITL_ESCALATION


def test_r7_high_volatility_x402_regime_refers_even_small_trade(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    volatile = sample_signal.model_copy(
        update={"regime": MarketRegime.HIGH_VOL, "volatility_bps": 420}
    )
    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=volatile,
        proposal=sample_proposal,
        recent_swaps=(),
        now_utc=FIXED_NOW,
    )
    assert decision.verdict == Verdict.REFER
    assert any(f.rule_id == RuleId.R7_HITL_ESCALATION for f in decision.findings)


def test_r7_strategist_dissent_refers_an_otherwise_clean_trade(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    dissenting = sample_proposal.model_copy(update={"strategist_dissent": True})
    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        proposal=dissenting,
        recent_swaps=(),
        now_utc=FIXED_NOW,
    )
    assert decision.verdict == Verdict.REFER
    assert [f.rule_id for f in decision.findings] == [RuleId.R7_HITL_ESCALATION]
    assert "dissent" in decision.findings[0].detail


def test_strategist_dissent_never_softens_a_declined_trade(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    breaching = sample_proposal.model_copy(
        update={"strategist_dissent": True, "max_slippage_bps": 500}
    )
    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        proposal=breaching,
        recent_swaps=(),
        now_utc=FIXED_NOW,
    )
    assert decision.verdict == Verdict.DECLINED
    assert decision.primary_rule == RuleId.R3_MAX_SLIPPAGE_EXCEEDED


def _swap(cycle_id: str, hbar: float, *, minutes_ago: int = 10) -> HistoricalSwap:
    return HistoricalSwap(
        cycle_id=cycle_id,
        token_in=WHBAR_ID,
        amount_in_base_units=int(hbar * 100_000_000),
        executed_at=FIXED_NOW - timedelta(minutes=minutes_ago),
        verdict=Verdict.APPROVED,
    )


def test_tier1_headroom_is_capped_by_auto_limit_float_and_window_budget(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
) -> None:
    def headroom(mirror: MirrorAccountSnapshot, swaps: tuple[HistoricalSwap, ...]) -> int:
        return tier1_autonomous_headroom(
            mandate=sample_mandate,
            mirror=mirror,
            recent_swaps=swaps,
            token_in=WHBAR_ID,
            now_utc=FIXED_NOW,
        )

    # 100 HBAR float, nothing spent: the 5 HBAR Tier-1 cap binds.
    assert headroom(sample_mirror, ()) == 500_000_000
    # 3 HBAR float keeps 1 HBAR for gas, leaving 2 HBAR usable.
    low_float = sample_mirror.model_copy(update={"hbar_tinybars": 300_000_000})
    assert headroom(low_float, ()) == 200_000_000
    # 48 of the 50 HBAR window already spent in Tier-2 trades: 2 HBAR remains.
    assert headroom(sample_mirror, (_swap("a", 24), _swap("b", 24))) == 200_000_000
    # Unknown input token has no allowed pair, so nothing may be placed.
    assert (
        tier1_autonomous_headroom(
            mandate=sample_mandate,
            mirror=sample_mirror,
            recent_swaps=(),
            token_in="0.0.999",
            now_utc=FIXED_NOW,
        )
        == 0
    )


def test_tier1_headroom_matches_the_structuring_rule_boundary(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    prior = (_swap("a", 4.5), _swap("b", 4.5))
    headroom = tier1_autonomous_headroom(
        mandate=sample_mandate,
        mirror=sample_mirror,
        recent_swaps=prior,
        token_in=WHBAR_ID,
        now_utc=FIXED_NOW,
    )
    # A third sub-cap trade may bring the total to exactly 2 x the 5 HBAR cap, no further.
    assert headroom == 100_000_000

    def verdict_for(amount: int) -> Verdict:
        return evaluate_trade_proposal(
            mandate=sample_mandate,
            mirror=sample_mirror,
            pool=sample_pool,
            signal=sample_signal,
            proposal=sample_proposal.model_copy(update={"amount_in_base_units": amount}),
            recent_swaps=prior,
            now_utc=FIXED_NOW,
        ).verdict

    assert verdict_for(headroom) == Verdict.APPROVED
    assert verdict_for(headroom + 1) == Verdict.DECLINED


def test_tier2_refer_uses_guardian_vault_balance_when_agent_holds_tier1_float(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    # Agent holds only an 8 HBAR Tier-1 hot float; Guardian Vault holds 950 HBAR.
    low_float_agent = sample_mirror.model_copy(update={"hbar_tinybars": 800_000_000})
    tier2 = sample_proposal.model_copy(update={"amount_in_base_units": 1_000_000_000})  # 10 HBAR

    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=low_float_agent,
        pool=sample_pool,
        signal=sample_signal,
        proposal=tier2,
        recent_swaps=(),
        now_utc=FIXED_NOW,
        guardian_hbar_tinybars=95_000_000_000,
    )
    assert decision.verdict == Verdict.REFER
    assert decision.primary_rule == RuleId.R7_HITL_ESCALATION


def test_primary_rule_identifies_declined_blocker_over_secondary_refer(
    sample_mandate: TradeMandate,
    sample_mirror: MirrorAccountSnapshot,
    sample_pool: PoolSnapshot,
    sample_signal: X402SignalReceipt,
    sample_proposal: TradeProposal,
) -> None:
    bad_slippage_tier2 = sample_proposal.model_copy(
        update={"amount_in_base_units": 1_200_000_000, "max_slippage_bps": 400}
    )
    decision = evaluate_trade_proposal(
        mandate=sample_mandate,
        mirror=sample_mirror,
        pool=sample_pool,
        signal=sample_signal,
        proposal=bad_slippage_tier2,
        recent_swaps=(),
        now_utc=FIXED_NOW,
        guardian_hbar_tinybars=95_000_000_000,
    )
    assert decision.verdict == Verdict.DECLINED
    assert decision.primary_rule == RuleId.R3_MAX_SLIPPAGE_EXCEEDED


def test_float_money_is_rejected_at_domain_boundary() -> None:
    with pytest.raises(ValidationError):
        TradeProposal(
            action=TradeAction.SWAP,
            token_in=WHBAR_ID,
            token_out=SAUCE_ID,
            router_id=ROUTER_ID,
            amount_in_base_units=2.5,  # type: ignore[arg-type]
            max_slippage_bps=100,
            thesis="Float amounts must fail strict int validation.",
            cited_signal_id="sig-1",
        )
