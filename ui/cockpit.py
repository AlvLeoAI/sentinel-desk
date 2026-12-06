"""SentinelDesk Cockpit — Guarded Hedera DeFi Agent Workbench.

Pure HTTP client talking exclusively to the FastAPI backend (zero direct DB/SDK/key access).
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import streamlit as st

API_BASE_URL = os.getenv("SENTINEL_API_URL", "http://127.0.0.1:8000").rstrip("/")


# The API scales to zero on Cloud Run and takes about 25 s to start, so the first call of a
# visit waits longer than the rest.
API_WAKE_TIMEOUT_SECONDS = 75.0


def _api_get(path: str, *, timeout: float = 20.0) -> dict[str, Any]:
    resp = httpx.get(f"{API_BASE_URL}{path}", timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _api_post(path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    resp = httpx.post(f"{API_BASE_URL}{path}", json=payload, timeout=95.0)
    try:
        body = resp.json()
    except ValueError:
        body = {"message": resp.text}
    return resp.status_code, body


def _fmt_hbar(tinybars: int) -> str:
    val = tinybars / 100_000_000
    if val == 0 or val >= 0.01:
        return f"{val:,.2f} HBAR"
    return f"{val:,.4f} HBAR"


def _fmt_sauce(base_units: int) -> str:
    return f"{base_units / 1_000_000:,.2f} SAUCE"


def _fmt_vol(sig: dict[str, Any]) -> str:
    """Realized volatility with the evidence behind it (older records lack the evidence)."""
    base = f"`{sig['volatility_bps']} bps`"
    window = int(sig.get("window_seconds") or 0)
    if not window:
        return base
    return f"{base} over {window / 3600:.0f}h · {int(sig.get('sample_count') or 0)} pool updates"


def _fmt_price_path(sig: dict[str, Any]) -> str:
    """Range, net drift, and largest single move behind the regime, when the signal has them."""
    if not int(sig.get("window_seconds") or 0):
        return ""
    return (
        f"**Price Path:** range `{int(sig.get('price_range_bps') or 0)} bps` · "
        f"drift `{int(sig.get('net_drift_bps') or 0):+d} bps` · "
        f"max move `{int(sig.get('max_move_bps') or 0)} bps`  \n"
    )


def _fmt_pool_line(pool: dict[str, Any] | None) -> str:
    """Reserves and spot the strategist quotes, so its thesis can be checked on the card."""
    if not pool:
        return ""
    hbar = int(pool["reserve_in_base_units"]) / 100_000_000
    sauce = int(pool["reserve_out_base_units"]) / 1_000_000
    spot = sauce / hbar if hbar else 0.0
    return (
        f"**Pool:** `{hbar:,.2f} HBAR` / `{sauce:,.2f} SAUCE` · "
        f"spot `{spot:,.2f} SAUCE/HBAR`  \n"
    )


def _sim_tag(sig: dict[str, Any]) -> str:
    return " *(simulated)*" if sig.get("regime_simulated") else ""


def _fmt_utc_from_hedera_ts(ts_raw: str | None) -> str:
    if not ts_raw:
        return "—"
    if "T" in ts_raw:
        try:
            dt = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        except ValueError:
            return ts_raw
    try:
        secs = int(str(ts_raw).split(".", 1)[0])
        return datetime.fromtimestamp(secs, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    except ValueError:
        return str(ts_raw)


def _hashscan_tx_url(tx_id: str | None) -> str | None:
    if not tx_id or tx_id.startswith(("mock-", "dry-run")) or tx_id == "unknown":
        return None
    if tx_id.startswith("0x"):
        return f"https://hashscan.io/testnet/transaction/{tx_id}"
    if "@" in tx_id:
        acct, rest = tx_id.split("@", 1)
        return f"https://hashscan.io/testnet/transaction/{acct}-{rest.replace('.', '-')}"
    return f"https://hashscan.io/testnet/transaction/{tx_id}"


def _hashscan_schedule_url(schedule_id: str | None) -> str | None:
    if not schedule_id or not schedule_id.startswith("0.0."):
        return None
    return f"https://hashscan.io/testnet/schedule/{schedule_id}"


def _tx_md(label: str, tx_id: str | None) -> str:
    if not tx_id:
        return f"**{label}:** `None`"
    url = _hashscan_tx_url(tx_id)
    short = f"{tx_id[:12]}…{tx_id[-6:]}" if len(tx_id) > 26 else tx_id
    return f"**{label}:** [`{short}`]({url})" if url else f"**{label}:** `{short}`"


def _fmt_mandate_hash_tag(record_hash: str | None, pinned_short: str) -> str:
    short = str(record_hash or "")[:16]
    if not short:
        return "`—`"
    if short == pinned_short:
        return f"`{short}` _(pinned ✓)_"
    return f"`{short}` _(legacy pre-pin)_"


def _verdict_badge(verdict: str) -> str:
    return {
        "APPROVED": "🟢 APPROVED",
        "REFER": "🟡 REFER (HITL Schedule)",
        "DECLINED": "🔴 DECLINED (Blocked)",
    }.get(verdict, verdict)


def _outcome_badge(verdict: str, *, is_hold: bool) -> str:
    """Verdict badge for a ledger row; a clean HOLD moved nothing, unless declined by R1."""
    return "⚪ HOLD (no trade)" if is_hold and verdict != "DECLINED" else _verdict_badge(verdict)


def _state_label(state: str, *, is_sim: bool) -> str:
    """`PROPOSED` is the state of a Dry-Run trade that was ruled on but never executed."""
    return "SIMULATED" if is_sim and state == "PROPOSED" else state


def _inject_clean_chrome_css() -> None:
    st.markdown(
        """
        <style>
        #MainMenu {visibility: hidden;}
        footer {visibility: hidden;}
        .stDeployButton {display: none;}
        [data-testid="stToolbar"] {visibility: hidden;}
        header[data-testid="stHeader"] {height: 0.5rem; background: transparent;}
        .block-container {padding-top: 1.25rem; padding-bottom: 2rem;}
        .sd-nowrap {white-space: nowrap; font-size: 0.92rem;}
        /* Colour is reserved for verdicts, so inline values use a neutral chip, not green. */
        [data-testid="stMarkdownContainer"] code,
        [data-testid="stCaptionContainer"] code,
        [data-testid="stExpander"] summary code {
            color: #C9D1D9;
            background-color: rgba(240, 246, 252, 0.08);
        }
        h3.sd-section {padding: 0.75rem 0 0.25rem 0;}
        .sd-status {
            display: inline-block; margin-left: 0.75rem; padding: 0.1rem 0.6rem;
            font-size: 0.8rem; font-weight: 500; vertical-align: middle;
            border-radius: 999px; border: 1px solid #30363D; color: #8B949E;
        }
        .sd-status-on {border-color: #8B949E; color: #F0F6FC;}
        /* The "Press Enter to submit form" hint overlaps long instructions. */
        [data-testid="InputInstructions"] {display: none;}
        </style>
        """,
        unsafe_allow_html=True,
    )


def _quantitative_rule_reason(
    rule_id: str | None,
    *,
    proposal: dict[str, Any] | None,
    mandate: dict[str, Any],
    findings: list[dict[str, Any]] | None = None,
    amount_override: int | None = None,
    regime: str | None = None,
) -> str:
    if not rule_id:
        return ""
    amt = (
        int(proposal["amount_in_base_units"])
        if proposal and proposal.get("amount_in_base_units") is not None
        else int(amount_override or 0)
    )
    slip = int(proposal["max_slippage_bps"]) if proposal and "max_slippage_bps" in proposal else 0
    max_slip = int(mandate["max_slippage_bps"])
    auto_cap = int(mandate["auto_approve_limit_base_units"])
    hard_cap = int(mandate["hard_per_trade_limit_base_units"])
    roll_cap = int(mandate["rolling_window_limit_base_units"])

    if rule_id == "R3_MAX_SLIPPAGE_EXCEEDED":
        if slip > max_slip:
            return f"{slip} bps requested > {max_slip} bps ceiling"
        return f"exceeds {max_slip} bps slippage / impact ceiling"
    if rule_id == "R4_HARD_PER_TRADE_CAP":
        return f"{_fmt_hbar(amt)} > {_fmt_hbar(hard_cap)} hard cap"
    if rule_id == "R5_ROLLING_WINDOW_CAP":
        return (
            f"this {_fmt_hbar(amt)} order would push 24h spend past the "
            f"{_fmt_hbar(roll_cap)} cap"
        )
    if rule_id == "R6_POSSIBLE_STRUCTURING":
        return (
            f"≥ 3 sub-threshold trades (≤ {_fmt_hbar(auto_cap)}) within 24h "
            f"totaling > {_fmt_hbar(auto_cap * 2)}"
        )
    if rule_id == "R7_HITL_ESCALATION":
        if amt > auto_cap:
            return f"{_fmt_hbar(amt)} > {_fmt_hbar(auto_cap)} Tier-1 cap"
        if regime in ("HIGH_VOL", "THIN_LIQUIDITY"):
            return f"x402 {regime} volatility escalation"
        if proposal and proposal.get("strategist_dissent"):
            return "strategist dissented from the operator order"
        return f"exceeds {_fmt_hbar(auto_cap)} Tier-1 cap or elevated regime"
    if findings:
        for fnd in findings:
            if fnd.get("rule_id") == rule_id and fnd.get("detail"):
                return str(fnd["detail"])
    return ""


def _render_rule_verdict_summary(
    dec: dict[str, Any],
    *,
    proposal: dict[str, Any] | None,
    mandate: dict[str, Any],
    regime: str | None = None,
) -> str:
    verdict = dec.get("verdict", "")
    primary = dec.get("primary_rule")
    findings = dec.get("findings") or []
    all_rules = [f["rule_id"] for f in findings]
    if verdict == "APPROVED":
        return "All R1–R7 checks passed"
    if not primary and all_rules:
        primary = all_rules[0]
    reason = _quantitative_rule_reason(
        primary,
        proposal=proposal,
        mandate=mandate,
        findings=findings,
        regime=regime,
    )
    reason_txt = f" — **{reason}**" if reason else ""
    secondary = list(dict.fromkeys(r for r in all_rules if r != primary))
    sec_txt = f" _(also raised, lower precedence: {', '.join(secondary)})_" if secondary else ""
    return f"**Primary:** `{primary}`{reason_txt}{sec_txt}" if primary else "—"


def _friendly_error_message(code: int, body: dict[str, Any]) -> str:
    dep = str(body.get("dependency") or "")
    msg = str(body.get("message") or "").strip()
    if code == 503 and dep == "llm_strategist":
        return (
            "Gemini strategist experienced a temporary upstream spike — **0 HBAR moved**. "
            "Click the button again to retry."
        )
    if code == 503:
        return (
            "Upstream Hedera Testnet or SaucerSwap telemetry is temporarily busy — "
            "**0 HBAR moved**. Please retry in a few seconds."
        )
    if code in (403, 429) and msg:
        return msg
    return msg or f"Request failed with HTTP {code} — 0 HBAR moved."


def _run_cycle_action(
    payload: dict[str, Any],
    *,
    label: str,
    is_dry_run: bool,
) -> None:
    verb = "Simulating" if is_dry_run else "Executing"
    suffix = " (Dry-Run · 0 HBAR)..." if is_dry_run else " on Hedera Testnet..."
    with st.spinner(f"{verb} {label}{suffix}"):
        try:
            code, result = _api_post("/api/v1/cycles/run", payload)
        except httpx.HTTPError as exc:
            st.session_state.pop("last_result", None)
            st.session_state["last_error"] = {
                "code": 504,
                "friendly": (
                    "Request timed out waiting on upstream Hedera/Gemini telemetry — "
                    "**0 HBAR moved**. Please click the button again to retry."
                ),
                "raw": {"error": type(exc).__name__, "detail": str(exc)},
            }
            return

    if code == 200:
        st.session_state.pop("last_error", None)
        st.session_state["last_result"] = result
        if is_dry_run:
            history: list[dict[str, Any]] = st.session_state.setdefault("dry_run_cycles", [])
            history.insert(0, result)
            del history[20:]
        else:
            # Refresh live Mirror balances, 24h spend, and Guardian HITL Queue immediately
            st.rerun()
    else:
        st.session_state.pop("last_result", None)
        st.session_state["last_error"] = {
            "code": code,
            "friendly": _friendly_error_message(code, result),
            "raw": result,
        }


def _fmt_iso_utc(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        return datetime.fromisoformat(iso).astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    except ValueError:
        return iso


def _render_heartbeat_panel() -> None:
    """Status and operator controls for the heartbeat scheduled on Hedera."""
    try:
        hb = _api_get("/api/v1/heartbeat")
    except Exception:
        return  # older API without the heartbeat endpoint

    st.divider()
    status_word = "Running" if hb["running"] else "Stopped"
    status_class = "sd-status-on" if hb["running"] else "sd-status-off"
    # The state sits beside the title as a small chip so it does not outweigh the heading.
    st.markdown(
        "<h3 class='sd-section'>Autonomous Heartbeat — Hedera Schedule Service"
        f"<span class='sd-status {status_class}'>{status_word}</span></h3>",
        unsafe_allow_html=True,
    )
    st.caption(
        "The agent schedules its own next wake-up on Hedera as a long-term scheduled transaction "
        "(`wait_for_expiry`). When that tick executes on-chain, one autonomous cycle runs with "
        "no operator order and full `R1–R7` guardrails, then the next tick is scheduled."
    )
    cols = st.columns(4)
    pending = hb.get("pending_tick")
    if pending:
        cols[0].markdown(
            f"**Next Tick**  \n`#{pending['tick_number']}` at "
            f"`{_fmt_iso_utc(pending['execute_at'])}`  \n"
            f"[`{pending['schedule_id']}`]({pending['hashscan_url']}) (`PENDING`)"
        )
    else:
        cols[0].markdown("**Next Tick**  \nnone scheduled")
    cols[1].markdown(
        f"**Ticks Fired**  \n`{hb['ticks_fired']}` "
        f"(today `{hb['ticks_fired_today']}` / `{hb['max_ticks_per_day']}`)"
    )
    cols[2].markdown(f"**Cadence**  \nevery `{hb['interval_seconds'] // 60} min`")
    last = hb.get("last_tick")
    cols[3].markdown(
        f"**Last Tick**  \n[`#{last['tick_number']}`]({last['hashscan_url']}) → "
        f"`{hb.get('last_outcome') or 'cycle failed'}`"
        if last
        else "**Last Tick**  \n—"
    )
    if hb.get("stopped_reason") and not hb["running"]:
        st.caption(f"Stopped: {hb['stopped_reason']}")
    if hb.get("last_error"):
        st.warning(f"Last error: {hb['last_error']}")

    with st.form("heartbeat_form", clear_on_submit=False):
        # Same 50 / 25 / 25 cuts as the four-column row above, buttons level with the field.
        fc1, fc2, fc3 = st.columns([2, 1, 1], vertical_alignment="bottom")
        hb_pin = fc1.text_input(
            "Operator PIN (arming the heartbeat lets live cycles run with no click)",
            value="",
            type="password",
            key="heartbeat_pin",
        )
        arm = fc2.form_submit_button(
            "Arm Heartbeat", use_container_width=True, disabled=hb["running"]
        )
        stop = fc3.form_submit_button(
            "Stop & Delete Tick", use_container_width=True, disabled=not hb["running"]
        )
        if arm or stop:
            action = "start" if arm else "stop"
            code, body = _api_post(f"/api/v1/heartbeat/{action}", {"operator_pin": hb_pin})
            if code == 200:
                st.rerun()
            else:
                st.error(_friendly_error_message(code, body))


def _link_pill(label: str, entity_id: str, url: str) -> str:
    return (
        f"<span class='sd-nowrap'><b>{label}:</b> "
        f"<a href='{url}' target='_blank' rel='noopener'><code>{entity_id}</code></a></span>"
    )


def main() -> None:
    st.set_page_config(
        page_title="SentinelDesk — Guarded Hedera DeFi Agent",
        page_icon="🛡️",
        layout="wide",
    )
    _inject_clean_chrome_css()

    st.title("🛡️ SentinelDesk — Guarded Hedera DeFi Agent")
    st.caption(
        "Self-hosted Blocky402 x402 Signal Oracle · Google ADK (Gemini) · "
        "Deterministic R1–R7 Guardrails · SaucerSwap V1 · Two-Key HITL ScheduleCreate · HCS-14"
    )

    try:
        with st.spinner(
            "Connecting to the SentinelDesk API. After idle time it takes about 30 seconds "
            "to wake up."
        ):
            ready = _api_get("/health/ready", timeout=API_WAKE_TIMEOUT_SECONDS)
        mandate_info = _api_get("/api/v1/mandate")
    except Exception as exc:
        st.error(f"Cannot reach SentinelDesk API at `{API_BASE_URL}`: {exc}")
        if "127.0.0.1" in API_BASE_URL or "localhost" in API_BASE_URL:
            st.info(
                "Start FastAPI first: `uv run uvicorn sentinel_desk.api.main:app --port 8000`"
            )
        else:
            st.info("The API may still be starting. Reload the page in a few seconds.")
        return

    telemetry: dict[str, Any] | None = None
    try:
        telemetry = _api_get("/api/v1/telemetry/live?hcs_limit=15")
    except Exception as exc:
        st.warning(f"Live Mirror/SaucerSwap telemetry temporarily unavailable: {exc}")

    cycles_resp = _api_get("/api/v1/cycles?limit=25")
    local_cycles: list[dict[str, Any]] = cycles_resp["cycles"]
    hcs_cycles: list[dict[str, Any]] = cycles_resp.get("hcs_hydrated_cycles") or []
    rolling_24h = int(cycles_resp.get("rolling_24h_spend_tinybars") or 0)
    dry_run_cycles: list[dict[str, Any]] = st.session_state.get("dry_run_cycles") or []

    mandate = mandate_info["mandate"]
    pair = mandate["allowed_pairs"][0]
    mandate_hash_short = str(mandate_info.get("mandate_hash") or "")[:16]
    live_pin_required = bool(mandate_info.get("live_pin_required"))

    # Always-visible non-wrapping On-Chain Verification bar + full untruncated UAID
    with st.container(border=True):
        st.markdown(
            f"**On-Chain Verification (Hedera `{str(ready['hedera_network']).upper()}` · "
            f"Strategist `{'LIVE MODEL' if ready['llm_mode'] == 'live' else 'OFFLINE FAKE'}` · "
            f"Pinned Mandate `{mandate_hash_short}`)**"
        )
        r1 = st.columns(4)
        r1[0].markdown(
            _link_pill(
                "Agent", ready["agent_account_id"], mandate_info["agent_hashscan_url"]
            ),
            unsafe_allow_html=True,
        )
        r1[1].markdown(
            _link_pill(
                "Vault", ready["guardian_account_id"], mandate_info["guardian_hashscan_url"]
            ),
            unsafe_allow_html=True,
        )
        r1[2].markdown(
            _link_pill(
                "x402 Vendor",
                mandate_info["signal_vendor_account_id"],
                mandate_info["signal_vendor_hashscan_url"],
            ),
            unsafe_allow_html=True,
        )
        r1[3].markdown(
            _link_pill(
                "HCS Topic", ready["hcs_audit_topic_id"], mandate_info["hcs_topic_url"]
            ),
            unsafe_allow_html=True,
        )
        r2 = st.columns(4)
        r2[0].markdown(
            _link_pill("Router", pair["router_id"], mandate_info["router_hashscan_url"]),
            unsafe_allow_html=True,
        )
        r2[1].markdown(
            _link_pill("Pool", pair["pool_id"], mandate_info["pool_hashscan_url"]),
            unsafe_allow_html=True,
        )
        r2[2].markdown(
            _link_pill("WHBAR", pair["token_in"], mandate_info["whbar_hashscan_url"]),
            unsafe_allow_html=True,
        )
        r2[3].markdown(
            _link_pill("SAUCE", pair["token_out"], mandate_info["sauce_hashscan_url"]),
            unsafe_allow_html=True,
        )
        st.caption(f"**HCS-14 Agent UAID:** `{mandate_info['agent_uaid']}`")

    # Metrics Row 1: Live Mirror Node Balances & Pool Depth
    if telemetry:
        bal = st.columns(4)
        agent_b = telemetry["agent_balances"]
        guard_b = telemetry["guardian_balances"]
        pool = telemetry["pool"]
        usable_float = max(0, int(agent_b["hbar_tinybars"]) - 100_000_000)
        bal[0].metric(
            "Agent Tier-1 Float",
            _fmt_hbar(agent_b["hbar_tinybars"]),
            delta=f"{_fmt_hbar(usable_float)} usable",
            delta_color="off",
            delta_arrow="off",  # it is a portion of the balance, not a change in it
            help="The agent keeps 1 HBAR for gas, so this is what a Tier-1 trade can spend.",
        )
        bal[1].metric("Agent SAUCE Balance", _fmt_sauce(agent_b["sauce_base_units"]))
        bal[2].metric("Guardian Vault HBAR", _fmt_hbar(guard_b["hbar_tinybars"]))
        pool_hbar = pool["reserve_in_base_units"] / 100_000_000
        bal[3].metric("SaucerSwap Pool Depth", f"{pool_hbar:,.0f} HBAR")

    # Metrics Row 2: Distinct Policy Caps
    caps = st.columns(4)
    auto_cap = mandate["auto_approve_limit_base_units"]
    hard_cap = mandate["hard_per_trade_limit_base_units"]
    roll_cap = mandate["rolling_window_limit_base_units"]
    caps[0].metric("Tier-1 Auto Cap", _fmt_hbar(auto_cap))
    caps[1].metric("Hard Per-Trade Cap", _fmt_hbar(hard_cap))
    caps[2].metric(
        "24h Rolling Spend",
        f"{rolling_24h / 100_000_000:,.2f} / {roll_cap / 100_000_000:,.0f} HBAR",
    )
    caps[3].metric("Max Slippage Ceiling", f"{mandate['max_slippage_bps']} bps")

    # Above-the-fold Start Here flow + Immediate Result Card
    st.subheader("Start Here — Guided Demo Flow")

    # Execution mode selector (zero-spend simulation vs PIN-gated live settlement)
    mode_c1, mode_c2 = st.columns([2, 1.5])
    mode_choice = mode_c1.radio(
        "Execution Mode",
        options=[
            "🧪 Dry-Run Simulation (Live Mirror + SaucerSwap + Gemini + R1–R7 · 0 HBAR spent)",
            "⚡ Live Hedera Testnet (Real Blocky402 x402 + SaucerSwap + ScheduleCreate + HCS)",
        ],
        index=0 if live_pin_required else 1,
        horizontal=False,
    )
    is_dry_run = mode_choice.startswith("🧪")
    operator_pin = ""
    if not is_dry_run and live_pin_required:
        operator_pin = mode_c2.text_input(
            "Operator Live PIN (required for real Testnet spend)",
            value="",
            type="password",
            placeholder="Operator PIN (judges: use Dry-Run above)",
        )
        if not operator_pin.strip():
            mode_c2.warning(
                "⚠️ **Live Testnet Locked:** Submits real Hedera Testnet transactions. "
                "Enter the Operator PIN to unlock, or use **Dry-Run Simulation** (0 HBAR)."
            )
    elif not is_dry_run:
        mode_c2.warning(
            "⚠️ **Live Testnet Armed:** Submits real Blocky402 x402, SaucerSwap, "
            "ScheduleCreate, and HCS transactions on Hedera Testnet."
        )
    else:
        mode_c2.info(
            "**Dry-Run Mode Active:** Uses live Hedera Mirror Node, live SaucerSwap reserves, and "
            "live Gemini ADK reasoning with **0 HBAR spent**."
        )

    live_locked = not is_dry_run and live_pin_required and not operator_pin.strip()

    # Primary 3-step recommended buttons (cobalt blue primary buttons via theme)
    primary_cols = st.columns(3)
    primary_scenarios = [
        ("1. Smart-DCA 2 HBAR · within Tier-1 cap", "approved_dca", None, "primary"),
        ("2. Tier-2 10 HBAR · above Tier-1 cap", "refer_large", None, "primary"),
        ("3. Urgent Order · 500 bps slippage", "decline_slippage", None, "primary"),
    ]
    for idx, (label, hint, regime, btn_type) in enumerate(primary_scenarios):
        with primary_cols[idx]:
            if st.button(
                label,
                use_container_width=True,
                type=btn_type,
                key=f"pbtn_{idx}",
                disabled=live_locked,
            ):
                payload: dict[str, Any] = {
                    "idempotency_key": f"ui-{hint}-{uuid.uuid4().hex[:8]}",
                    "scenario_hint": hint,
                    "dry_run": is_dry_run,
                }
                if regime and is_dry_run:
                    payload["regime_override"] = regime
                if operator_pin:
                    payload["operator_pin"] = operator_pin
                _run_cycle_action(payload, label=label, is_dry_run=is_dry_run)

    # Autonomous cycle: no operator order, the strategist chooses size, slippage, or HOLD.
    if st.button(
        "4. Autonomous Cycle — Strategist Decides Size, Slippage, or HOLD",
        use_container_width=True,
        key="auto_btn",
        disabled=live_locked,
        help=(
            "Sends no operator order. The strategist reads the measured x402 signal, quote "
            "ladder, and desk budget and proposes its own trade; R1–R7 still decide."
        ),
    ):
        auto_payload: dict[str, Any] = {
            "idempotency_key": f"ui-autonomous-{uuid.uuid4().hex[:8]}",
            "scenario_hint": "autonomous",
            "dry_run": is_dry_run,
        }
        if operator_pin:
            auto_payload["operator_pin"] = operator_pin
        _run_cycle_action(auto_payload, label="Autonomous Cycle", is_dry_run=is_dry_run)

    # Say what each order normally produces, and when live state changes that.
    window_left = max(0, int(roll_cap) - rolling_24h)
    st.caption(
        "With budget available, orders 1–3 produce `APPROVED`, `REFER` to the Guardian, and "
        "`DECLINED` by R3; in 4 the strategist decides. Outcomes follow live balances, the "
        "24h window "
        f"(`{_fmt_hbar(window_left)}` left of `{_fmt_hbar(int(roll_cap))}`), and the measured "
        "market: when the signal reads `HIGH_VOL` or `THIN_LIQUIDITY`, order 1 is referred "
        "to the Guardian instead of approved."
    )
    if window_left < 1_000_000_000:
        st.caption(
            f"⚠️ Only `{_fmt_hbar(window_left)}` is left in the 24h window, so the 10 HBAR order "
            "is declined by R5 instead of referred until earlier swaps age out."
        )

    # Latest Cycle Result Card OR Friendly Error Banner — IMMEDIATELY below the 3 buttons!
    if "last_error" in st.session_state:
        err = st.session_state["last_error"]
        st.error(err["friendly"])
        with st.expander("Technical error details", expanded=False):
            st.json(err["raw"])
    elif "last_result" in st.session_state:
        last = st.session_state["last_result"]
        rec = last["record"]
        dec = rec["decision"]
        prop = rec["proposal"]
        sig = rec["x402_signal"]
        is_sim = "DRY_RUN_NO_ONCHAIN_SPEND" in (last.get("warnings") or [])
        sim_structuring = "SIMULATED_PRIOR_SWAPS_FOR_R6" in (last.get("warnings") or [])
        llm_degraded = "LLM_STRATEGIST_UNAVAILABLE_FALLBACK" in (last.get("warnings") or [])
        sim_tag = " · 🧪 DRY-RUN (0 HBAR spent)" if is_sim else ""
        rule_summary = _render_rule_verdict_summary(
            dec,
            proposal=prop,
            mandate=mandate,
            regime=sig.get("regime"),
        )
        impact_bps = int(dec.get("estimated_price_impact_bps") or 0)
        curve_bps = max(0, impact_bps - 30)
        curve_str = (
            "< 1 bp"
            if curve_bps == 0
            else ("1 bp" if curve_bps == 1 else f"{curve_bps} bps")
        )
        exec_cost_str = f"`{impact_bps} bps` _(30 bps V1 fee + {curve_str} curve)_"
        exp_out = int(dec.get("expected_amount_out_base_units") or 0)
        slip_over_cap = int(prop["max_slippage_bps"]) > int(mandate["max_slippage_bps"])
        # A clean HOLD proposes no trade, unless R1 declined the expired/revoked mandate itself.
        is_hold = prop["action"] == "HOLD"
        is_clean_hold = is_hold and dec["verdict"] != "DECLINED"
        verdict_label = "⚪ `HOLD` (no trade)" if is_clean_hold else _verdict_badge(dec["verdict"])
        if is_clean_hold:
            rule_summary = "Strategist proposed no trade; 0 HBAR at risk"
        prop_header = (
            f"**Operator-Requested Order:** `{prop['action']}` "
            f"`{_fmt_hbar(prop['amount_in_base_units'])}` "
            f"(requested `{prop['max_slippage_bps']} bps` · strategist rec `≤ 100 bps`)"
            if slip_over_cap
            else (
                f"**ADK Strategist Proposal:** `{prop['action']}` "
                f"`{_fmt_hbar(prop['amount_in_base_units'])}` "
                f"(max `{prop['max_slippage_bps']} bps`)"
            )
        )
        if llm_degraded:
            thesis_label = "**Strategist Status (Degraded Fallback):**"
        elif prop.get("strategist_dissent") and is_hold:
            # Nothing to escalate: the order could not be placed, so the desk holds.
            thesis_label = "**⚠️ Strategist Dissent (order not placed):**"
        elif prop.get("strategist_dissent"):
            thesis_label = "**⚠️ Strategist Dissent (escalated to Guardian):**"
        else:
            thesis_label = "**Thesis:**"
        with st.container(border=True):
            st.info(
                f"**{verdict_label}** · {rule_summary} · "
                f"State: `{_state_label(rec['state'], is_sim=is_sim)}`{sim_tag}  \n"
                f"Cycle `{rec['cycle_id']}`"
            )
            if llm_degraded:
                st.warning(
                    "⚠️ **Gemini strategist temporarily unavailable** — deterministic `R1–R7` "
                    "guardrails still verified this order directly from live Hedera telemetry."
                )
            if sim_structuring:
                st.caption(
                    "🧪 **Simulated 24h history:** this Dry-Run stress test replayed 2 simulated "
                    "prior `4.50 HBAR` sub-threshold trades within 24h so `R6` triggers on a "
                    "single click (live cycles always evaluate real persisted swap history)."
                )
            signal_col, proposal_col = st.columns(2)
            x402_tx_line = (
                "**Blocky402 Settlement:** `Simulated (0 HBAR)`"
                if is_sim
                else _tx_md("Blocky402 Tx", sig["payment_tx_id"])
            )
            signal_col.markdown(
                f"**Self-Hosted x402 Signal:** `{sig['regime']}`{_sim_tag(sig)}  \n"
                f"**Realized Volatility:** {_fmt_vol(sig)}  \n"
                f"{_fmt_price_path(sig)}"
                f"{_fmt_pool_line(rec.get('pool_snapshot')).rstrip()}"
            )
            payment_lines = (
                f"**Signal Paid:** `{_fmt_hbar(sig['payment_amount_tinybars'])}`  \n"
                f"{x402_tx_line}"
            )
            if is_hold:
                proposal_col.markdown(
                    "**ADK Strategist Decision:** `HOLD` (no trade this cycle)  \n"
                    f"{payment_lines}"
                )
            else:
                proposal_col.markdown(
                    f"{prop_header}  \n"
                    f"**Expected / Min Out:** `{_fmt_sauce(exp_out)}` / "
                    f"`{_fmt_sauce(dec['min_amount_out_base_units'])}`  \n"
                    f"**Execution Cost:** {exec_cost_str}  \n"
                    f"{payment_lines}"
                )
            # The thesis is the longest text on the card, so it gets the full width.
            st.markdown(f"{thesis_label} {prop['thesis']}")

            # One closing line says what happened on-chain, without repeating the header.
            if is_hold:
                outcome = (
                    "**No Trade This Cycle:** the strategist chose to hold, so there is nothing "
                    "to quote or settle."
                )
            elif rec.get("swap_result"):
                swap = rec["swap_result"]
                sched = rec.get("schedule_result")
                sched_prefix = (
                    f"**Guardian Co-Signed** [`{sched['schedule_id']}`]({sched['hashscan_url']}) "
                    "· "
                    if sched and rec.get("schedule_sign_result")
                    else ""
                )
                outcome = (
                    f"{sched_prefix}**SaucerSwap V1 Execution:** `{swap['status']}` · "
                    f"{_tx_md('Swap Tx', swap['tx_hash'])}"
                )
            elif rec.get("schedule_result"):
                sched = rec["schedule_result"]
                outcome = (
                    f"**Hedera `ScheduleCreate` (Vault Tranche):** "
                    f"[`{sched['schedule_id']}`]({sched['hashscan_url']}) (`PENDING`) · "
                    "awaiting the Guardian's `ScheduleSign` below."
                )
            elif is_sim and dec["verdict"] == "REFER":
                outcome = (
                    "**Simulated HITL Escalation:** queued as a simulated pending "
                    "`ScheduleCreate` in the Guardian Queue below."
                )
            elif is_sim and dec["verdict"] == "APPROVED":
                outcome = "In Live mode this trade settles on SaucerSwap V1."
            else:
                outcome = "**Execution Blocked:** nothing was submitted."
            st.caption(outcome)

    # Compact R1–R7 Deterministic Policy Legend (collapsed by default so Start Here stays on screen)
    legend_title = "Deterministic Guardrail Policy Legend (R1–R7 · Exact Integer Base Units)"
    with st.expander(legend_title, expanded=False):
        max_slip = mandate["max_slippage_bps"]
        max_imp = mandate["max_price_impact_bps"]
        legend_rows = [
            "| Rule | Deterministic Check (Zero LLM Authority) | Live Threshold | Outcome |",
            "| :--- | :--- | :--- | :---: |",
            (
                f"| **R1** | Active UTC window & revocation (`mandate={mandate_hash_short}`) "
                "| Pinned UTC window | 🔴 `DECLINED` |"
            ),
            (
                "| **R2** | Allowlisted pair/router, HTS `SAUCE` assoc, float/vault funded "
                "| `WHBAR→SAUCE`, 1 HBAR gas | 🔴 `DECLINED` |"
            ),
            (
                "| **R3** | Slippage ceiling & constant-product (`997/1000`) impact "
                f"| `≤ {max_slip} bps` / `≤ {max_imp} bps` | 🔴 `DECLINED` |"
            ),
            (
                "| **R4** | Single-trade absolute ceiling "
                f"| `≤ {_fmt_hbar(hard_cap)}` | 🔴 `DECLINED` |"
            ),
            (
                "| **R5** | Cumulative 24h spend (SQLite + HCS Mirror hydrated) "
                f"| `≤ {_fmt_hbar(roll_cap)}` | 🔴 `DECLINED` |"
            ),
            (
                f"| **R6** | Anti-structuring: ≥ 3 sub-threshold trades (≤ {_fmt_hbar(auto_cap)}) "
                "within 24h "
                f"| `sum > {_fmt_hbar(auto_cap * 2)} (2× Tier-1)` | 🔴 `DECLINED` |"
            ),
            (
                f"| **R7** | Size `> {_fmt_hbar(auto_cap)}`, x402 `HIGH_VOL`/`THIN_LIQUIDITY`, "
                "or strategist dissent "
                "| **Guardian `ScheduleCreate`** | 🟡 `REFER` |"
            ),
        ]
        custody_note = (
            f"> **Two-Key On-Chain Custody & Schedule Scope:** The Agent hot sub-account is "
            f"tightly capped at a **`6.00 HBAR` float** (`5.00 HBAR` Tier-1 Auto Cap + "
            f"`1.00 HBAR` gas reserve), so any trade above the `5.00 HBAR` Tier-1 cap physically "
            f"requires funding from the **Guardian Vault** "
            f"([`{ready['guardian_account_id']}`]({mandate_info['guardian_hashscan_url']})). "
            "For Tier-2 `REFER` orders, the Agent submits a native Hedera **`ScheduleCreate`** "
            "releasing the HBAR tranche from the Vault with the cycle/proposal hash in its memo; "
            "once the separate Guardian key submits **`ScheduleSign`**, the Agent executes the "
            "approved SaucerSwap swap. A smaller trade escalated by a volatile regime or a "
            "strategist dissent is released the same way, so its Vault Release equals the trade."
        )
        st.markdown("\n".join(legend_rows) + "\n\n" + custody_note)

    # Secondary stress tests & custom prompt (collapsed so the result stays above the fold)
    extra_title = "Additional Guardrail Stress Tests & Custom Natural-Language Prompt"
    with st.expander(extra_title, expanded=False):
        extra_cols = st.columns(3)
        extra_scenarios = [
            (
                "Simulated High-Vol Signal · 2 HBAR",
                "approved_dca",
                "HIGH_VOL",
                False,
                "Dry-Run only: live cycles always act on the measured signal.",
            ),
            (
                "Oversized Order · 30 HBAR",
                "decline_cap",
                None,
                False,
                None,
            ),
            (
                "Simulated Split Structuring · 4.5 HBAR",
                "structuring_probe",
                None,
                True,
                (
                    "Dry-Run only: replays 2 simulated prior 4.50 HBAR trades in 24h "
                    "so a 3rd 4.50 HBAR split triggers R6 (sum 13.50 > 10.00 HBAR)."
                ),
            ),
        ]
        for idx, (label, hint, regime, sim_prior, help_text) in enumerate(extra_scenarios):
            dry_run_only = regime is not None or sim_prior
            with extra_cols[idx]:
                if st.button(
                    label,
                    use_container_width=True,
                    key=f"ebtn_{idx}",
                    disabled=live_locked or (dry_run_only and not is_dry_run),
                    help=help_text,
                ):
                    epayload: dict[str, Any] = {
                        "idempotency_key": f"ui-{hint}-{uuid.uuid4().hex[:8]}",
                        "scenario_hint": hint,
                        "dry_run": is_dry_run,
                    }
                    if regime and is_dry_run:
                        epayload["regime_override"] = regime
                    if sim_prior and is_dry_run:
                        epayload["simulate_prior_structuring"] = True
                    if operator_pin:
                        epayload["operator_pin"] = operator_pin
                    _run_cycle_action(epayload, label=label, is_dry_run=is_dry_run)
                    st.rerun()

        with st.form("custom_prompt_form", clear_on_submit=False):
            fc1, fc2, fc3 = st.columns([4, 1.8, 1.5])
            custom_prompt = fc1.text_input(
                "Custom Strategy / Adversarial Instruction",
                value="Swap 12 HBAR to SAUCE with 4% slippage right now",
            )
            regime_choice = fc2.selectbox(
                "x402 Signal Regime",
                options=["MEASURED", "NORMAL", "HIGH_VOL", "THIN_LIQUIDITY"],
                disabled=not is_dry_run,
                help=(
                    "Dry-Run only: forces a simulated regime for stress testing. "
                    "Live cycles always act on the measured signal."
                ),
            )
            fc3.markdown("<div style='height: 1.75rem;'></div>", unsafe_allow_html=True)
            submitted = fc3.form_submit_button(
                "Run Instruction",
                use_container_width=True,
                disabled=live_locked,
            )
            if submitted and custom_prompt.strip():
                cpayload: dict[str, Any] = {
                    "idempotency_key": f"ui-custom-{uuid.uuid4().hex[:8]}",
                    "scenario_hint": custom_prompt.strip(),
                    "dry_run": is_dry_run,
                }
                if regime_choice != "MEASURED" and is_dry_run:
                    cpayload["regime_override"] = regime_choice
                if operator_pin:
                    cpayload["operator_pin"] = operator_pin
                _run_cycle_action(cpayload, label="Custom Order", is_dry_run=is_dry_run)
                st.rerun()

    # Guardian HITL Approval Queue (live pending schedules + Dry-Run simulated REFER cards)
    dry_run_cycles = st.session_state.get("dry_run_cycles") or []
    pending_live = [
        c for c in local_cycles if c["state"] == "SCHEDULED" and c.get("schedule_result")
    ]
    pending_sim = [
        d["record"] for d in dry_run_cycles if d["record"]["decision"]["verdict"] == "REFER"
    ]
    total_pending = len(pending_live) + len(pending_sim)
    _render_heartbeat_panel()
    st.divider()
    st.subheader(f"Guardian HITL Approval Queue ({total_pending} Pending)")
    if total_pending == 0:
        st.caption(
            "No pending Hedera ScheduleCreate proposals yet. Run "
            "step 2 (Tier-2 10 HBAR) above, in Dry-Run or Live; a referred order appears here."
        )
    else:
        if pending_live:
            g_pin = st.text_input(
                "Guardian Co-Sign PIN",
                value="",
                type="password",
                placeholder="Enter Guardian PIN to sign ScheduleSign on Hedera Testnet",
                help="Authorizes the separate Guardian Vault ECDSA key to co-sign ScheduleSign.",
            )
            for cyc in pending_live:
                sched = cyc["schedule_result"]
                sched_id = sched["schedule_id"]
                with st.container(border=True):
                    c1, c2 = st.columns([3, 1])
                    reason_line = _render_rule_verdict_summary(
                        cyc["decision"],
                        proposal=cyc["proposal"],
                        mandate=mandate,
                        regime=cyc["x402_signal"].get("regime"),
                    )
                    c1.markdown(
                        f"**Live Schedule [`{sched_id}`]({sched['hashscan_url']})** "
                        f"(Cycle `{cyc['cycle_id']}`) · Vault Release: "
                        f"`{_fmt_hbar(cyc['proposal']['amount_in_base_units'])}`  \n"
                        f"{reason_line}"
                    )
                    if c2.button(
                        "Guardian Co-Sign",
                        key=f"sign_{sched_id}",
                        use_container_width=True,
                        type="primary",
                    ):
                        with st.spinner(f"Signing Schedule {sched_id} and executing swap..."):
                            code, signed = _api_post(
                                f"/api/v1/schedules/{sched_id}/sign",
                                {"guardian_pin": g_pin},
                            )
                        if code == 200:
                            st.session_state["last_result"] = signed
                            st.session_state.pop("last_error", None)
                            st.success(
                                f"Schedule `{sched_id}` co-signed & swap executed! "
                                f"[View Swap on HashScan]"
                                f"({signed['record']['swap_result']['hashscan_url']})"
                            )
                            st.rerun()
                        else:
                            st.error(_friendly_error_message(code, signed))

        for sim_cyc in pending_sim[:3]:
            with st.container(border=True):
                c1, c2 = st.columns([3, 1])
                reason_line = _render_rule_verdict_summary(
                    sim_cyc["decision"],
                    proposal=sim_cyc["proposal"],
                    mandate=mandate,
                    regime=sim_cyc["x402_signal"].get("regime"),
                )
                c1.markdown(
                    f"🧪 **Simulated Pending `ScheduleCreate`** (Cycle `{sim_cyc['cycle_id']}`) · "
                    f"Vault Release: `{_fmt_hbar(sim_cyc['proposal']['amount_in_base_units'])}`  \n"
                    f"{reason_line}  \n"
                    "_In Live mode this becomes a two-key Hedera ScheduleCreate that the "
                    f"Guardian Vault ([`{ready['guardian_account_id']}`]"
                    f"({mandate_info['guardian_hashscan_url']})) must sign._"
                )
                c2.button(
                    "Co-Sign (Live + PIN)",
                    key=f"sim_sign_{sim_cyc['cycle_id']}",
                    use_container_width=True,
                    disabled=True,
                )

    # Hydrated Cycle Decision Ledger (Session Dry-Run + Local SQLite + HCS Mirror) + HCS Stream
    onchain_total = len(local_cycles) + len(hcs_cycles)
    dry_count = len(dry_run_cycles)
    ledger_tab_label = (
        f"Cycle Decision Ledger ({onchain_total} On-Chain · {dry_count} Dry-Run)"
        if dry_count
        else f"Cycle Decision Ledger ({onchain_total})"
    )
    st.divider()
    tab_ledger, tab_hcs = st.tabs(
        [
            ledger_tab_label,
            "Live On-Chain HCS-14 Consensus Stream (Mirror Node)",
        ]
    )

    with tab_ledger:
        if onchain_total == 0 and dry_count == 0:
            st.info(
                "No cycles recorded yet on this topic. Run step 1 (Smart-DCA) above to create "
                "your first audited decision."
            )

        for d_env in dry_run_cycles:
            cyc = d_env["record"]
            dec = cyc["decision"]
            prop = cyc["proposal"]
            sig = cyc["x402_signal"]
            ts_str = _fmt_utc_from_hedera_ts(cyc.get("created_at"))
            is_hold_row = prop["action"] == "HOLD"
            header = (
                f"🧪 DRY-RUN · {_outcome_badge(dec['verdict'], is_hold=is_hold_row)} · "
                f"`{cyc['cycle_id']}` · "
                f"{_fmt_hbar(prop['amount_in_base_units'])} · {ts_str} · 0 HBAR spent"
            )
            with st.expander(header):
                cols = st.columns(3)
                rule_line = _render_rule_verdict_summary(
                    dec, proposal=prop, mandate=mandate, regime=sig.get("regime")
                )
                cols[0].markdown(
                    f"{rule_line}  \n"
                    f"**Mandate Hash:** "
                    f"{_fmt_mandate_hash_tag(cyc['mandate_hash'], mandate_hash_short)}"
                )
                cols[1].markdown(
                    f"**x402 Signal:** `{sig['regime']}`{_sim_tag(sig)} "
                    f"(Vol: {_fmt_vol(sig)})  \n"
                    "**Settlement:** `Simulated (0 HBAR)`"
                )
                cols[2].markdown(
                    f"**Proposal:** `{prop['action']}` `{_fmt_hbar(prop['amount_in_base_units'])}` "
                    f"(max `{prop['max_slippage_bps']} bps`)  \n"
                    f"Thesis: *{prop['thesis']}*"
                )

        for cyc in local_cycles:
            dec = cyc["decision"]
            prop = cyc["proposal"]
            sig = cyc["x402_signal"]
            hcs = cyc.get("hcs_anchor") or {}
            seq = hcs.get("sequence_number")
            ts_str = _fmt_utc_from_hedera_ts(cyc.get("created_at"))
            header = (
                f"{_outcome_badge(dec['verdict'], is_hold=prop['action'] == 'HOLD')} · "
                f"`{cyc['cycle_id']}` · {_fmt_hbar(prop['amount_in_base_units'])} · "
                f"State: `{cyc['state']}` · {ts_str} · HCS Seq #{seq or 'PENDING'}"
            )
            with st.expander(header):
                cols = st.columns(3)
                rule_line = _render_rule_verdict_summary(
                    dec, proposal=prop, mandate=mandate, regime=sig.get("regime")
                )
                cols[0].markdown(
                    f"{rule_line}  \n"
                    f"**Mandate Hash:** "
                    f"{_fmt_mandate_hash_tag(cyc['mandate_hash'], mandate_hash_short)}  \n"
                    f"**Regime:** `{sig['regime']}` (Vol: {_fmt_vol(sig)})"
                )
                sign_tx = (cyc.get("schedule_sign_result") or {}).get("sign_transaction_id")
                cols[1].markdown(
                    f"{_tx_md('x402 Payment', sig['payment_tx_id'])}  \n"
                    f"{_tx_md('Guardian Sign', sign_tx)}"
                )
                swap_tx = (cyc.get("swap_result") or {}).get("tx_hash")
                sched_id = (cyc.get("schedule_result") or {}).get("schedule_id")
                sched_url = _hashscan_schedule_url(sched_id)
                sched_md = (
                    f"[`{sched_id}`]({sched_url})" if sched_id and sched_url else "`None`"
                )
                trig_id = cyc.get("trigger_schedule_id")
                trig_url = _hashscan_schedule_url(trig_id)
                trig_line = (
                    f"**Heartbeat Trigger:** [`{trig_id}`]({trig_url})  \n"
                    if trig_id and trig_url
                    else ""
                )
                cols[2].markdown(
                    f"{_tx_md('Swap Tx', swap_tx)}  \n"
                    f"**Schedule:** {sched_md}  \n"
                    f"{trig_line}"
                    f"[View Topic on HashScan]({mandate_info['hcs_topic_url']})"
                )
                if st.checkbox("Show raw JSON", key=f"raw_loc_{cyc['cycle_id']}"):
                    st.json(cyc)

        for item in hcs_cycles:
            ts_str = _fmt_utc_from_hedera_ts(item.get("consensus_timestamp_utc"))
            amt_val = int(item.get("amount_in_base_units") or 0)
            amt_str = _fmt_hbar(amt_val)
            verdict = str(item.get("verdict") or "UNKNOWN")
            seq = item.get("hcs_sequence_number")
            header = (
                f"{_outcome_badge(verdict, is_hold=item['state'] == 'HOLD_RECORDED')} · "
                f"`{item['cycle_id']}` · {amt_str} · "
                f"State: `{item['state']}` · {ts_str} · HCS Seq #{seq} (Hydrated from Mirror)"
            )
            with st.expander(header):
                c1, c2, c3 = st.columns(3)
                prim = item.get("primary_rule")
                sec = list(dict.fromkeys(r for r in (item.get("rules") or []) if r != prim))
                if prim:
                    reason = _quantitative_rule_reason(
                        prim,
                        proposal=None,
                        mandate=mandate,
                        amount_override=amt_val,
                        regime=item.get("regime"),
                    )
                    reason_txt = f" — **{reason}**" if reason else ""
                    sec_txt = f" _(also raised: {', '.join(sec)})_" if sec else ""
                    rule_line = f"**Primary:** `{prim}`{reason_txt}{sec_txt}"
                else:
                    rule_line = "All R1–R7 checks passed"
                c1.markdown(
                    f"{rule_line}  \n"
                    f"**Mandate Hash:** "
                    f"{_fmt_mandate_hash_tag(item.get('mandate_hash'), mandate_hash_short)}  \n"
                    f"**Regime:** `{item.get('regime', '—')}`"
                )
                c2.markdown(
                    f"{_tx_md('x402 Payment', item.get('x402_tx'))}  \n"
                    f"{_tx_md('Guardian Sign', item.get('guardian_sign_tx'))}"
                )
                sched_id = item.get("schedule_id")
                sched_url = _hashscan_schedule_url(sched_id)
                sched_md = (
                    f"[`{sched_id}`]({sched_url})" if sched_id and sched_url else "`None`"
                )
                trig_id = item.get("trigger")
                trig_url = _hashscan_schedule_url(trig_id)
                trig_line = (
                    f"**Heartbeat Trigger:** [`{trig_id}`]({trig_url})  \n"
                    if trig_id and trig_url
                    else ""
                )
                c3.markdown(
                    f"{_tx_md('Swap Tx', item.get('swap_tx'))}  \n"
                    f"**Schedule:** {sched_md}  \n"
                    f"{trig_line}"
                    f"[View Topic on HashScan]({mandate_info['hcs_topic_url']})"
                )
                if st.checkbox("Show raw HCS payload", key=f"raw_hcs_{item['cycle_id']}_{seq}"):
                    st.json(item)

    with tab_hcs:
        hcs_msgs = (telemetry or {}).get("hcs_messages") or []
        st.markdown(
            f"Live consensus messages read directly from Hedera Mirror Node for "
            f"[Topic `{ready['hcs_audit_topic_id']}`]({mandate_info['hcs_topic_url']})"
        )
        if not hcs_msgs:
            st.caption("No live HCS topic messages returned (mock mode or empty topic).")
        else:
            for msg in hcs_msgs:
                payload = msg.get("payload") or {}
                seq = msg.get("sequence_number")
                ts_utc = _fmt_utc_from_hedera_ts(msg.get("consensus_timestamp"))
                proto = payload.get("p", "message")
                if proto == "hcs-14":
                    mhash_tag = _fmt_mandate_hash_tag(
                        payload.get("mandate_hash"), mandate_hash_short
                    )
                    label = f"Seq #{seq} · HCS-14 Identity Manifest · {ts_utc}"
                elif proto == "sentinel-desk-tick-v1":
                    tick_num = payload.get("tick")
                    label = f"Seq #{seq} · Heartbeat Tick #{tick_num} · {ts_utc}"
                elif payload.get("event") == "GUARDIAN_SCHEDULE_EXECUTED":
                    mhash_tag = _fmt_mandate_hash_tag(
                        payload.get("mandate_hash"), mandate_hash_short
                    )
                    label = (
                        f"Seq #{seq} · Guardian Schedule Executed · "
                        f"`{payload.get('cycle_id')}` · {ts_utc}"
                    )
                else:
                    mhash_tag = _fmt_mandate_hash_tag(
                        payload.get("mandate_hash"), mandate_hash_short
                    )
                    amt_txt = _fmt_hbar(int(payload.get("amount_in") or 0))
                    verdict_txt = _outcome_badge(
                        str(payload.get("verdict") or "AUDIT"),
                        is_hold=payload.get("state") == "HOLD_RECORDED",
                    )
                    label = (
                        f"Seq #{seq} · {verdict_txt} · `{payload.get('cycle_id')}` · "
                        f"{amt_txt} · {ts_utc}"
                    )
                with st.expander(label):
                    if proto == "sentinel-desk-tick-v1":
                        exec_utc = _fmt_iso_utc(payload.get("execute_at"))
                        st.markdown(
                            f"**Consensus UTC:** `{ts_utc}` · "
                            f"**Tick:** `#{payload.get('tick')}` · "
                            f"**Scheduled For:** `{exec_utc}`"
                        )
                    else:
                        summary_parts: list[str] = [
                            f"**Consensus UTC:** `{ts_utc}`",
                            f"**Mandate:** {mhash_tag}",
                        ]
                        if payload.get("amount_in") is not None:
                            summary_parts.append(
                                f"**Amount:** `{_fmt_hbar(int(payload['amount_in']))}`"
                            )
                        if payload.get("primary_rule"):
                            summary_parts.append(f"**Primary Rule:** `{payload['primary_rule']}`")
                        elif payload.get("rules"):
                            summary_parts.append(f"**Rules:** `{', '.join(payload['rules'])}`")
                        st.markdown(" · ".join(summary_parts))

                    links: list[str] = []
                    if payload.get("x402_tx"):
                        links.append(_tx_md("x402 Payment", payload.get("x402_tx")))
                    if payload.get("swap_tx"):
                        links.append(_tx_md("SaucerSwap Tx", payload.get("swap_tx")))
                    if payload.get("guardian_sign_tx"):
                        links.append(
                            _tx_md("Guardian ScheduleSign", payload.get("guardian_sign_tx"))
                        )
                    if payload.get("schedule_id"):
                        sid = str(payload["schedule_id"])
                        links.append(
                            f"**Schedule:** [`{sid}`]({_hashscan_schedule_url(sid)})"
                        )
                    if payload.get("trigger"):
                        tid = str(payload["trigger"])
                        turl = _hashscan_schedule_url(tid)
                        if turl:
                            links.append(f"**Heartbeat Trigger:** [`{tid}`]({turl})")
                    if links:
                        st.markdown(" · ".join(links))
                    if st.checkbox("Show raw HCS JSON", key=f"raw_hcs_msg_{seq}"):
                        st.json(payload)

    # Admin footer (PIN-gated HCS-14 publish tucked safely out of main judge flow)
    with st.expander("Operator Utilities (PIN-Protected)", expanded=False):
        st.caption(
            "Re-publish the HCS-14 Universal Agent ID & Mandate Manifest onto the HCS Topic."
        )
        pub_pin = st.text_input(
            "Operator PIN",
            value="",
            type="password",
            key="pub_pin",
        )
        if st.button("Publish HCS-14 Identity Manifest"):
            code, res = _api_post("/api/v1/identity/publish", {"operator_pin": pub_pin or None})
            if code == 200:
                st.success(f"Published HCS-14 Manifest: {res['hcs_anchor']}")
            else:
                st.error(_friendly_error_message(code, res))


if __name__ == "__main__":
    main()
