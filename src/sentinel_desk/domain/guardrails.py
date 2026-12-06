"""Pure deterministic 3-way DeFi guardrail engine (R1-R7).

Zero I/O, zero wall-clock reads, zero floating-point math, zero LLM calls.
Precedence within a cycle is strictly most-restrictive wins:
    DECLINED > REFER > APPROVED
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

from sentinel_desk.domain.models import (
    AllowedPair,
    BaseUnits,
    GuardrailDecision,
    HistoricalSwap,
    MarketRegime,
    MirrorAccountSnapshot,
    PoolSnapshot,
    RuleFinding,
    RuleId,
    TradeAction,
    TradeMandate,
    TradeProposal,
    Verdict,
    X402SignalReceipt,
    sha256_digest,
)

# Minimum HBAR gas buffer (1.0 HBAR = 100_000_000 tinybars) preserved on the agent account.
MIN_GAS_RESERVE_TINYBARS = 100_000_000
STRUCTURING_MIN_SUB_CAP_TRADES = 3
SAUCERSWAP_V1_FEE_NUMERATOR = 997
SAUCERSWAP_V1_FEE_DENOMINATOR = 1000
BPS_SCALE = 10_000


def quote_constant_product_out(
    amount_in: int,
    reserve_in: int,
    reserve_out: int,
) -> int:
    """Exact integer UniswapV2 / SaucerSwap V1 output calculation (0.30% LP fee)."""
    if amount_in <= 0 or reserve_in <= 0 or reserve_out <= 0:
        return 0
    amount_in_with_fee = amount_in * SAUCERSWAP_V1_FEE_NUMERATOR
    numerator = amount_in_with_fee * reserve_out
    denominator = (reserve_in * SAUCERSWAP_V1_FEE_DENOMINATOR) + amount_in_with_fee
    return numerator // denominator


def compute_min_amount_out(expected_out: int, max_slippage_bps: int) -> int:
    """Apply exact integer basis-point slippage bound."""
    if expected_out <= 0:
        return 0
    return (expected_out * (BPS_SCALE - max_slippage_bps)) // BPS_SCALE


def estimate_price_impact_bps(
    amount_in: int,
    expected_out: int,
    reserve_in: int,
    reserve_out: int,
) -> int:
    """Exact integer price impact in basis points vs. mid-price."""
    if amount_in <= 0 or reserve_in <= 0 or reserve_out <= 0:
        return 0
    ideal_out = (amount_in * reserve_out) // reserve_in
    if ideal_out <= 0:
        return BPS_SCALE
    if expected_out >= ideal_out:
        return 0
    impact = ((ideal_out - expected_out) * BPS_SCALE) // ideal_out
    return min(BPS_SCALE, max(0, impact))


def _find_allowed_pair(
    mandate: TradeMandate,
    proposal: TradeProposal,
) -> AllowedPair | None:
    for pair in mandate.allowed_pairs:
        if (
            pair.token_in == proposal.token_in
            and pair.token_out == proposal.token_out
            and pair.router_id == proposal.router_id
        ):
            return pair
    return None


def _available_input_balance(
    pair: AllowedPair,
    mirror: MirrorAccountSnapshot,
) -> int:
    if pair.token_in_symbol.upper() in ("HBAR", "WHBAR"):
        token_bal = mirror.token_balances.get(pair.token_in, 0)
        usable_hbar = max(0, mirror.hbar_tinybars - MIN_GAS_RESERVE_TINYBARS)
        return max(usable_hbar, token_bal)
    return mirror.token_balances.get(pair.token_in, 0)


def _window_swaps(
    recent_swaps: Sequence[HistoricalSwap],
    *,
    token_in: str,
    now_utc: datetime,
    window_seconds: int,
) -> list[HistoricalSwap]:
    cutoff = now_utc - timedelta(seconds=window_seconds)
    seen_ids: set[str] = set()
    matched: list[HistoricalSwap] = []
    for swap in recent_swaps:
        if swap.cycle_id in seen_ids:
            continue
        if swap.token_in != token_in:
            continue
        if swap.verdict == Verdict.DECLINED:
            continue
        if cutoff < swap.executed_at <= now_utc:
            seen_ids.add(swap.cycle_id)
            matched.append(swap)
    return matched


def tier1_autonomous_headroom(
    *,
    mandate: TradeMandate,
    mirror: MirrorAccountSnapshot,
    recent_swaps: Sequence[HistoricalSwap],
    token_in: str,
    now_utc: datetime,
) -> int:
    """Largest swap that would still clear R2 balance, R5, R6, and the R7 size tier right now.

    Advisory input for the strategist so it can size within what the desk may do on its own.
    `evaluate_trade_proposal` remains the only authority on the verdict.
    """
    pair = next((p for p in mandate.allowed_pairs if p.token_in == token_in), None)
    if pair is None:
        return 0
    in_window = _window_swaps(
        recent_swaps,
        token_in=token_in,
        now_utc=now_utc,
        window_seconds=mandate.rolling_window_seconds,
    )
    auto_cap = mandate.auto_approve_limit_base_units
    window_remaining = mandate.rolling_window_limit_base_units - sum(
        s.amount_in_base_units for s in in_window
    )
    headroom = min(auto_cap, window_remaining, _available_input_balance(pair, mirror))
    sub_cap_prior = [s for s in in_window if s.amount_in_base_units <= auto_cap]
    if len(sub_cap_prior) + 1 >= STRUCTURING_MIN_SUB_CAP_TRADES:
        structuring_threshold = min(mandate.rolling_window_limit_base_units, auto_cap * 2)
        headroom = min(
            headroom,
            structuring_threshold - sum(s.amount_in_base_units for s in sub_cap_prior),
        )
    return max(0, headroom)


def evaluate_trade_proposal(
    *,
    mandate: TradeMandate,
    mirror: MirrorAccountSnapshot,
    pool: PoolSnapshot,
    signal: X402SignalReceipt,
    proposal: TradeProposal,
    recent_swaps: Sequence[HistoricalSwap],
    now_utc: datetime,
    guardian_hbar_tinybars: int | None = None,
) -> GuardrailDecision:
    """Evaluate a proposed DeFi action through deterministic guardrails R1-R7."""
    if now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware UTC")

    mandate_hash = sha256_digest(mandate)
    proposal_hash = sha256_digest(proposal)
    findings: list[RuleFinding] = []

    # R1: Active mandate window and revocation status
    if mandate.revoked:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R1_MANDATE_ACTIVE,
                outcome="DECLINED",
                detail=f"Mandate {mandate.mandate_id} is revoked.",
            )
        )
    elif not (mandate.valid_from <= now_utc < mandate.valid_until):
        findings.append(
            RuleFinding(
                rule_id=RuleId.R1_MANDATE_ACTIVE,
                outcome="DECLINED",
                detail=(
                    f"Evaluation time {now_utc.isoformat()} is outside mandate window "
                    f"[{mandate.valid_from.isoformat()}, {mandate.valid_until.isoformat()})."
                ),
            )
        )

    # Clean HOLD short-circuit (still respects R1 mandate validity)
    if proposal.action == TradeAction.HOLD:
        declined_findings = [f for f in findings if f.outcome == "DECLINED"]
        verdict = Verdict.DECLINED if declined_findings else Verdict.APPROVED
        return GuardrailDecision(
            verdict=verdict,
            primary_rule=declined_findings[0].rule_id if declined_findings else None,
            findings=tuple(findings),
            expected_amount_out_base_units=0,
            min_amount_out_base_units=0,
            estimated_price_impact_bps=0,
            mandate_hash=mandate_hash,
            proposal_hash=proposal_hash,
            is_hold=True,
        )

    # R2: Pair/router allowlist, pool match, token association, and balance sufficiency
    allowed_pair = _find_allowed_pair(mandate, proposal)
    if allowed_pair is None:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R2_PAIR_AND_ACCOUNT_READY,
                outcome="DECLINED",
                detail=(
                    f"Pair {proposal.token_in}->{proposal.token_out} on router "
                    f"{proposal.router_id} is not on mandate allowlist."
                ),
            )
        )
    else:
        if (
            pool.pool_id != allowed_pair.pool_id
            or pool.router_id != allowed_pair.router_id
            or pool.token_in != allowed_pair.token_in
            or pool.token_out != allowed_pair.token_out
        ):
            findings.append(
                RuleFinding(
                    rule_id=RuleId.R2_PAIR_AND_ACCOUNT_READY,
                    outcome="DECLINED",
                    detail=f"Pool snapshot {pool.pool_id} does not match approved pair contract.",
                )
            )
        if mirror.account_id != mandate.agent_account_id:
            findings.append(
                RuleFinding(
                    rule_id=RuleId.R2_PAIR_AND_ACCOUNT_READY,
                    outcome="DECLINED",
                    detail="Mirror Node snapshot account does not match mandate agent account.",
                )
            )
        if proposal.token_out not in mirror.associated_tokens:
            findings.append(
                RuleFinding(
                    rule_id=RuleId.R2_PAIR_AND_ACCOUNT_READY,
                    outcome="DECLINED",
                    detail=(
                        f"Output HTS token {proposal.token_out} is not associated with "
                        f"agent account {mirror.account_id}."
                    ),
                )
            )
        available = _available_input_balance(allowed_pair, mirror)
        is_tier2_vault_funded = (
            proposal.amount_in_base_units > mandate.auto_approve_limit_base_units
            and proposal.amount_in_base_units <= mandate.hard_per_trade_limit_base_units
            and allowed_pair.token_in_symbol.upper() in ("HBAR", "WHBAR")
        )
        if is_tier2_vault_funded and guardian_hbar_tinybars is not None:
            usable_vault = max(0, guardian_hbar_tinybars - MIN_GAS_RESERVE_TINYBARS)
            if usable_vault < proposal.amount_in_base_units:
                findings.append(
                    RuleFinding(
                        rule_id=RuleId.R2_PAIR_AND_ACCOUNT_READY,
                        outcome="DECLINED",
                        detail=(
                            f"Insufficient Guardian Vault balance for Tier-2 ScheduleCreate: "
                            f"vault_usable={usable_vault}, "
                            f"requested={proposal.amount_in_base_units}."
                        ),
                    )
                )
        elif available < proposal.amount_in_base_units:
            findings.append(
                RuleFinding(
                    rule_id=RuleId.R2_PAIR_AND_ACCOUNT_READY,
                    outcome="DECLINED",
                    detail=(
                        f"Insufficient Tier-1 Agent hot-float balance: available={available}, "
                        f"requested={proposal.amount_in_base_units}."
                    ),
                )
            )

    # Deterministic AMM quote, minimum output, and price impact
    expected_out = quote_constant_product_out(
        proposal.amount_in_base_units,
        pool.reserve_in_base_units,
        pool.reserve_out_base_units,
    )
    min_out = compute_min_amount_out(expected_out, proposal.max_slippage_bps)
    price_impact_bps = estimate_price_impact_bps(
        proposal.amount_in_base_units,
        expected_out,
        pool.reserve_in_base_units,
        pool.reserve_out_base_units,
    )

    # R3: Max slippage & pool price impact bounds
    if proposal.max_slippage_bps > mandate.max_slippage_bps:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R3_MAX_SLIPPAGE_EXCEEDED,
                outcome="DECLINED",
                detail=(
                    f"Proposed slippage {proposal.max_slippage_bps} bps exceeds mandate ceiling "
                    f"{mandate.max_slippage_bps} bps."
                ),
            )
        )
    if price_impact_bps > mandate.max_price_impact_bps:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R3_MAX_SLIPPAGE_EXCEEDED,
                outcome="DECLINED",
                detail=(
                    f"Estimated pool price impact {price_impact_bps} bps exceeds ceiling "
                    f"{mandate.max_price_impact_bps} bps."
                ),
            )
        )
    if expected_out == 0 or min_out == 0:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R3_MAX_SLIPPAGE_EXCEEDED,
                outcome="DECLINED",
                detail="Computed expected or minimum output is zero base units.",
            )
        )

    # R4: Hard per-trade cap
    if proposal.amount_in_base_units > mandate.hard_per_trade_limit_base_units:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R4_HARD_PER_TRADE_CAP,
                outcome="DECLINED",
                detail=(
                    f"Trade size {proposal.amount_in_base_units} exceeds hard per-trade cap "
                    f"{mandate.hard_per_trade_limit_base_units}."
                ),
            )
        )

    # R5 & R6: Rolling window velocity cap & anti-structuring detection
    in_window = _window_swaps(
        recent_swaps,
        token_in=proposal.token_in,
        now_utc=now_utc,
        window_seconds=mandate.rolling_window_seconds,
    )
    rolling_total = sum(s.amount_in_base_units for s in in_window) + proposal.amount_in_base_units
    if rolling_total > mandate.rolling_window_limit_base_units:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R5_ROLLING_WINDOW_CAP,
                outcome="DECLINED",
                detail=(
                    f"Rolling window spend {rolling_total} exceeds limit "
                    f"{mandate.rolling_window_limit_base_units} across "
                    f"{len(in_window) + 1} trades."
                ),
            )
        )

    sub_cap_prior = [
        s for s in in_window if s.amount_in_base_units <= mandate.auto_approve_limit_base_units
    ]
    is_current_sub_cap = proposal.amount_in_base_units <= mandate.auto_approve_limit_base_units
    sub_cap_count = len(sub_cap_prior) + (1 if is_current_sub_cap else 0)
    sub_cap_total = sum(s.amount_in_base_units for s in sub_cap_prior) + (
        proposal.amount_in_base_units if is_current_sub_cap else 0
    )
    structuring_threshold = min(
        mandate.rolling_window_limit_base_units,
        mandate.auto_approve_limit_base_units * 2,
    )
    if (
        is_current_sub_cap
        and sub_cap_count >= STRUCTURING_MIN_SUB_CAP_TRADES
        and sub_cap_total > structuring_threshold
    ):
        findings.append(
            RuleFinding(
                rule_id=RuleId.R6_POSSIBLE_STRUCTURING,
                outcome="DECLINED",
                detail=(
                    f"Detected {sub_cap_count} sub-auto-cap trades totaling {sub_cap_total} "
                    f"(threshold {structuring_threshold}) in rolling window."
                ),
            )
        )

    # R7: Tier-2 HITL escalation (trade size, elevated x402 regime, or strategist dissent)
    if proposal.amount_in_base_units > mandate.auto_approve_limit_base_units:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R7_HITL_ESCALATION,
                outcome="REFER",
                detail=(
                    f"Trade size {proposal.amount_in_base_units} exceeds Tier-1 autonomous cap "
                    f"{mandate.auto_approve_limit_base_units}; requires Guardian ScheduleSign."
                ),
            )
        )
    if signal.regime in (MarketRegime.HIGH_VOL, MarketRegime.THIN_LIQUIDITY):
        findings.append(
            RuleFinding(
                rule_id=RuleId.R7_HITL_ESCALATION,
                outcome="REFER",
                detail=(
                    f"x402 market signal {signal.signal_id} reports {signal.regime.value} "
                    f"({signal.volatility_bps} bps); escalating to Guardian ScheduleSign."
                ),
            )
        )

    if proposal.strategist_dissent:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R7_HITL_ESCALATION,
                outcome="REFER",
                detail=(
                    "Strategist dissented from the operator order it forwarded; "
                    "escalating to Guardian ScheduleSign."
                ),
            )
        )

    # Strict precedence: DECLINED > REFER > APPROVED
    declined_findings = [f for f in findings if f.outcome == "DECLINED"]
    refer_findings = [f for f in findings if f.outcome == "REFER"]
    if declined_findings:
        verdict = Verdict.DECLINED
        primary_rule: RuleId | None = declined_findings[0].rule_id
    elif refer_findings:
        verdict = Verdict.REFER
        primary_rule = refer_findings[0].rule_id
    else:
        verdict = Verdict.APPROVED
        primary_rule = None

    return GuardrailDecision(
        verdict=verdict,
        primary_rule=primary_rule,
        findings=tuple(findings),
        expected_amount_out_base_units=expected_out,
        min_amount_out_base_units=min_out,
        estimated_price_impact_bps=price_impact_bps,
        mandate_hash=mandate_hash,
        proposal_hash=proposal_hash,
        is_hold=False,
    )


def revalidate_scheduled_approval(
    *,
    mandate: TradeMandate,
    pool: PoolSnapshot,
    proposal: TradeProposal,
    quoted_min_amount_out_base_units: BaseUnits,
    recent_swaps: Sequence[HistoricalSwap],
    now_utc: datetime,
) -> tuple[RuleFinding, ...]:
    """Re-evaluate R1, live-pool R3 (impact & min_out drift), and 24h R5 before ScheduleSign.

    Closes the TOCTOU gap between proposal creation and Guardian co-signing (up to 30 minutes).
    Returns an empty tuple if execution is still within policy; otherwise returns blocking
    DECLINED findings so /sign rejects with HTTP 403 before releasing Vault funds.
    """
    findings: list[RuleFinding] = []

    # R1: Mandate must still be active and unrevoked at signing time
    if mandate.revoked:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R1_MANDATE_ACTIVE,
                outcome="DECLINED",
                detail="Mandate has been revoked since proposal creation.",
            )
        )
    if now_utc < mandate.valid_from or now_utc >= mandate.valid_until:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R1_MANDATE_ACTIVE,
                outcome="DECLINED",
                detail=(
                    f"Mandate is outside active UTC window "
                    f"[{mandate.valid_from.isoformat()}, {mandate.valid_until.isoformat()})."
                ),
            )
        )

    # R3: Re-quote against current pool reserves so stale quotes / shifted pools block before
    # Vault funds are released to the hot agent account.
    fresh_expected_out = quote_constant_product_out(
        proposal.amount_in_base_units,
        pool.reserve_in_base_units,
        pool.reserve_out_base_units,
    )
    fresh_min_out = compute_min_amount_out(fresh_expected_out, proposal.max_slippage_bps)
    fresh_impact_bps = estimate_price_impact_bps(
        proposal.amount_in_base_units,
        fresh_expected_out,
        pool.reserve_in_base_units,
        pool.reserve_out_base_units,
    )
    if proposal.max_slippage_bps > mandate.max_slippage_bps:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R3_MAX_SLIPPAGE_EXCEEDED,
                outcome="DECLINED",
                detail=(
                    f"Proposed slippage {proposal.max_slippage_bps} bps exceeds mandate ceiling "
                    f"{mandate.max_slippage_bps} bps."
                ),
            )
        )
    if fresh_impact_bps > mandate.max_price_impact_bps:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R3_MAX_SLIPPAGE_EXCEEDED,
                outcome="DECLINED",
                detail=(
                    f"Current pool price impact {fresh_impact_bps} bps exceeds ceiling "
                    f"{mandate.max_price_impact_bps} bps at signing time."
                ),
            )
        )
    if fresh_expected_out == 0 or fresh_min_out == 0:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R3_MAX_SLIPPAGE_EXCEEDED,
                outcome="DECLINED",
                detail="Current pool reserves yield zero expected or minimum output.",
            )
        )
    elif fresh_expected_out < quoted_min_amount_out_base_units:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R3_MAX_SLIPPAGE_EXCEEDED,
                outcome="DECLINED",
                detail=(
                    f"Pool shifted since proposal: fresh quote {fresh_expected_out} is below "
                    f"quoted min_out floor {quoted_min_amount_out_base_units}; refusing "
                    "ScheduleSign before releasing Vault funds."
                ),
            )
        )

    # R5: Re-check rolling 24h cumulative spend against all swaps executed so far
    in_window = _window_swaps(
        recent_swaps,
        token_in=proposal.token_in,
        now_utc=now_utc,
        window_seconds=mandate.rolling_window_seconds,
    )
    rolling_total = sum(s.amount_in_base_units for s in in_window) + proposal.amount_in_base_units
    if rolling_total > mandate.rolling_window_limit_base_units:
        findings.append(
            RuleFinding(
                rule_id=RuleId.R5_ROLLING_WINDOW_CAP,
                outcome="DECLINED",
                detail=(
                    f"Rolling 24h spend {rolling_total} would exceed limit "
                    f"{mandate.rolling_window_limit_base_units} across "
                    f"{len(in_window) + 1} trades."
                ),
            )
        )

    return tuple(findings)
