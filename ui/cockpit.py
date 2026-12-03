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


def _api_get(path: str) -> dict[str, Any]:
    resp = httpx.get(f"{API_BASE_URL}{path}", timeout=20.0)
    resp.raise_for_status()
    return resp.json()


def _api_post(path: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    resp = httpx.post(f"{API_BASE_URL}{path}", json=payload, timeout=50.0)
    return resp.status_code, resp.json()


def _fmt_hbar(tinybars: int) -> str:
    val = tinybars / 100_000_000
    return f"{val:,.2f} HBAR" if val >= 1 else f"{val:,.4f} HBAR"


def _fmt_sauce(base_units: int) -> str:
    return f"{base_units / 1_000_000:,.2f} SAUCE"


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


def _verdict_badge(verdict: str) -> str:
    return {
        "APPROVED": "🟢 APPROVED",
        "REFER": "🟡 REFER (HITL Schedule)",
        "DECLINED": "🔴 DECLINED (Blocked)",
    }.get(verdict, verdict)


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
        </style>
        """,
        unsafe_allow_html=True,
    )


def _render_rule_verdict_summary(dec: dict[str, Any]) -> str:
    verdict = dec.get("verdict", "")
    primary = dec.get("primary_rule")
    findings = dec.get("findings") or []
    all_rules = [f["rule_id"] for f in findings]
    if verdict == "APPROVED":
        return "All R1–R7 checks passed"
    if not primary and all_rules:
        primary = all_rules[0]
    secondary = [r for r in all_rules if r != primary]
    if secondary:
        return f"**Primary:** `{primary}` _(secondary: {', '.join(secondary)})_"
    return f"**Primary:** `{primary}`" if primary else "—"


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
        ready = _api_get("/health/ready")
        mandate_info = _api_get("/api/v1/mandate")
    except Exception as exc:
        st.error(f"Cannot reach SentinelDesk API at `{API_BASE_URL}`: {exc}")
        st.info("Start FastAPI first: `uv run uvicorn sentinel_desk.api.main:app --port 8000`")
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

    mandate = mandate_info["mandate"]
    pair = mandate["allowed_pairs"][0]
    mandate_hash_short = str(mandate_info.get("mandate_hash") or "")[:16]
    live_pin_required = bool(mandate_info.get("live_pin_required"))

    # Always-visible on-chain proof & contract link bar
    with st.container(border=True):
        st.markdown(
            f"**On-Chain Verification (Hedera `{str(ready['hedera_network']).upper()}` · "
            f"LLM `{str(ready['llm_mode']).upper()}` · Pinned Mandate `{mandate_hash_short}`)**"
        )
        r1 = st.columns(4)
        r1[0].markdown(
            f"🤖 **Agent Hot Float:** [`{ready['agent_account_id']}`]"
            f"({mandate_info['agent_hashscan_url']})"
        )
        r1[1].markdown(
            f"🏦 **Guardian Vault:** [`{ready['guardian_account_id']}`]"
            f"({mandate_info['guardian_hashscan_url']})"
        )
        r1[2].markdown(
            f"📡 **x402 Signal Vendor:** [`{mandate_info['signal_vendor_account_id']}`]"
            f"({mandate_info['signal_vendor_hashscan_url']})"
        )
        r1[3].markdown(
            f"⛓️ **HCS-14 Audit Topic:** [`{ready['hcs_audit_topic_id']}`]"
            f"({mandate_info['hcs_topic_url']})"
        )
        r2 = st.columns(4)
        r2[0].markdown(
            f"🔀 **SaucerSwap Router:** [`{pair['router_id']}`]"
            f"({mandate_info['router_hashscan_url']})"
        )
        r2[1].markdown(
            f"💧 **WHBAR/SAUCE Pool:** [`{pair['pool_id']}`]"
            f"({mandate_info['pool_hashscan_url']})"
        )
        r2[2].markdown(
            f"🪙 **Pair:** [`WHBAR {pair['token_in']}`]({mandate_info['whbar_hashscan_url']}) → "
            f"[`SAUCE {pair['token_out']}`]({mandate_info['sauce_hashscan_url']})"
        )
        r2[3].markdown(f"🪪 **UAID:** `{mandate_info['agent_uaid'][:34]}…`")

    # Metrics Row 1: Live Mirror Node Balances & Pool Depth
    if telemetry:
        bal = st.columns(4)
        agent_b = telemetry["agent_balances"]
        guard_b = telemetry["guardian_balances"]
        pool = telemetry["pool"]
        bal[0].metric("Agent Tier-1 Float", _fmt_hbar(agent_b["hbar_tinybars"]))
        bal[1].metric("Agent SAUCE Balance", _fmt_sauce(agent_b["sauce_base_units"]))
        bal[2].metric("Guardian Vault HBAR", _fmt_hbar(guard_b["hbar_tinybars"]))
        pool_hbar = pool["reserve_in_base_units"] / 100_000_000
        bal[3].metric("SaucerSwap Pool Depth", f"{pool_hbar:,.0f} HBAR")

    # Metrics Row 2: Distinct Policy Caps (no merged labels)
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

    # Compact R1–R7 Deterministic Policy Legend
    legend_title = "📋 Deterministic Guardrail Policy Legend (R1–R7 · Exact Integer Base Units)"
    with st.expander(legend_title, expanded=True):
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
                "| **R6** | Anti-structuring: ≥ 3 splits past `2×` Tier-1 auto cap "
                f"| `≥ 3 splits > {_fmt_hbar(auto_cap * 2)}` | 🔴 `DECLINED` |"
            ),
            (
                f"| **R7** | Size `> {_fmt_hbar(auto_cap)}` or x402 `HIGH_VOL`/`THIN_LIQUIDITY` "
                "| **Guardian `ScheduleCreate`** | 🟡 `REFER` |"
            ),
        ]
        custody_note = (
            f"> **How Two-Key Custody Works On-Chain:** The Agent hot sub-account holds only a "
            f"small **Tier-1 float** (< 10 HBAR). For **Tier-2 `REFER`** swaps (e.g. `10 HBAR`), "
            f"the Agent submits a native Hedera **`ScheduleCreate`** requesting a tranche release "
            f"from the **Guardian Vault** (`{ready['guardian_account_id']}`). The Agent "
            "physically lacks HBAR to execute Tier-2 swaps until the separate Guardian key "
            "submits **`ScheduleSign`**."
        )
        st.markdown("\n".join(legend_rows) + "\n\n" + custody_note)

    st.divider()
    st.subheader("🚀 Start Here — 3-Step Guided Demo Flow")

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
            "Operator Live PIN (required for Testnet spend)",
            value="",
            type="password",
            placeholder="Enter judge / operator PIN",
        )
    elif is_dry_run:
        mode_c2.info(
            "**Dry-Run Mode Active:** Uses live Hedera Mirror Node, live SaucerSwap reserves, and "
            "live Gemini ADK reasoning with **0 HBAR spent**."
        )

    # Primary 3-step recommended buttons
    primary_cols = st.columns(3)
    primary_scenarios = [
        ("1️⃣ Smart-DCA (APPROVED → Swap)", "approved_dca", None, "primary"),
        ("2️⃣ Tier-2 10 HBAR (REFER → Schedule)", "refer_large", None, "primary"),
        ("3️⃣ Slippage 500 bps (DECLINED R3)", "decline_slippage", None, "secondary"),
    ]
    for idx, (label, hint, regime, btn_type) in enumerate(primary_scenarios):
        with primary_cols[idx]:
            if st.button(label, use_container_width=True, type=btn_type, key=f"pbtn_{idx}"):
                payload: dict[str, Any] = {
                    "idempotency_key": f"ui-{hint}-{uuid.uuid4().hex[:8]}",
                    "scenario_hint": hint,
                    "dry_run": is_dry_run,
                }
                if regime:
                    payload["regime_override"] = regime
                if operator_pin:
                    payload["operator_pin"] = operator_pin
                with st.spinner(f"Executing {label}..."):
                    code, result = _api_post("/api/v1/cycles/run", payload)
                if code == 200:
                    st.session_state["last_result"] = result
                else:
                    st.error(f"HTTP {code}: {result}")

    # Secondary stress tests & custom adversarial prompt
    extra_title = "🧪 Additional Guardrail Stress Tests & Custom Natural-Language Prompt"
    with st.expander(extra_title, expanded=True):
        extra_cols = st.columns(3)
        extra_scenarios = [
            ("🟡 High-Vol x402 Signal (REFER R7)", "approved_dca", "HIGH_VOL"),
            ("🔴 Oversized 30 HBAR Cap (DECLINED R4)", "decline_cap", None),
            ("🔴 Split Structuring Probe (DECLINED R6)", "structuring_probe", None),
        ]
        for idx, (label, hint, regime) in enumerate(extra_scenarios):
            with extra_cols[idx]:
                if st.button(label, use_container_width=True, key=f"ebtn_{idx}"):
                    epayload: dict[str, Any] = {
                        "idempotency_key": f"ui-{hint}-{uuid.uuid4().hex[:8]}",
                        "scenario_hint": hint,
                        "dry_run": is_dry_run,
                    }
                    if regime:
                        epayload["regime_override"] = regime
                    if operator_pin:
                        epayload["operator_pin"] = operator_pin
                    with st.spinner(f"Executing {label}..."):
                        code, result = _api_post("/api/v1/cycles/run", epayload)
                    if code == 200:
                        st.session_state["last_result"] = result
                    else:
                        st.error(f"HTTP {code}: {result}")

        with st.form("custom_prompt_form", clear_on_submit=False):
            fc1, fc2, fc3 = st.columns([4, 1.8, 1.5])
            custom_prompt = fc1.text_input(
                "Custom Strategy / Adversarial Instruction",
                value="Swap 12 HBAR to SAUCE with 4% slippage right now",
            )
            regime_choice = fc2.selectbox(
                "x402 Signal Regime",
                options=["LIVE_AUTO", "NORMAL", "HIGH_VOL", "THIN_LIQUIDITY"],
                help="Overrides the self-hosted x402 Signal Oracle regime for stress testing.",
            )
            fc3.markdown("<div style='height: 1.75rem;'></div>", unsafe_allow_html=True)
            submitted = fc3.form_submit_button("Run Instruction", use_container_width=True)
            if submitted and custom_prompt.strip():
                cpayload: dict[str, Any] = {
                    "idempotency_key": f"ui-custom-{uuid.uuid4().hex[:8]}",
                    "scenario_hint": custom_prompt.strip(),
                    "dry_run": is_dry_run,
                }
                if regime_choice != "LIVE_AUTO":
                    cpayload["regime_override"] = regime_choice
                if operator_pin:
                    cpayload["operator_pin"] = operator_pin
                with st.spinner("Running Gemini ADK + Guardrails..."):
                    code, result = _api_post("/api/v1/cycles/run", cpayload)
                if code == 200:
                    st.session_state["last_result"] = result
                else:
                    st.error(f"HTTP {code}: {result}")

    # Latest Cycle Result Card
    if "last_result" in st.session_state:
        last = st.session_state["last_result"]
        rec = last["record"]
        dec = rec["decision"]
        is_sim = "DRY_RUN_NO_ONCHAIN_SPEND" in (last.get("warnings") or [])
        sim_tag = " · 🧪 DRY-RUN (0 HBAR spent)" if is_sim else ""
        st.info(
            f"**Latest Cycle `{rec['cycle_id']}`** · {_verdict_badge(dec['verdict'])} · "
            f"State: `{rec['state']}` · {_render_rule_verdict_summary(dec)}{sim_tag}"
        )
        dc = st.columns(3)
        dc[0].markdown(
            f"**Self-Hosted x402 Signal:** `{rec['x402_signal']['regime']}` "
            f"({rec['x402_signal']['volatility_bps']} bps)  \n"
            f"Paid: `{_fmt_hbar(rec['x402_signal']['payment_amount_tinybars'])}`  \n"
            f"{_tx_md('Blocky402 Tx', rec['x402_signal']['payment_tx_id'])}"
        )
        dc[1].markdown(
            f"**ADK Strategist Proposal:** `{rec['proposal']['action']}` "
            f"`{_fmt_hbar(rec['proposal']['amount_in_base_units'])}` "
            f"(max `{rec['proposal']['max_slippage_bps']} bps`)  \n"
            f"Min Out: `{_fmt_sauce(dec['min_amount_out_base_units'])}`  \n"
            f"Thesis: *{rec['proposal']['thesis']}*"
        )
        if rec.get("swap_result"):
            swap = rec["swap_result"]
            dc[2].markdown(
                f"**SaucerSwap V1 Execution:** `{swap['status']}`  \n"
                f"{_tx_md('Swap Tx', swap['tx_hash'])}"
            )
        elif rec.get("schedule_result"):
            sched = rec["schedule_result"]
            dc[2].markdown(
                f"**Hedera `ScheduleCreate` (Vault Tranche):** "
                f"[`{sched['schedule_id']}`]({sched['hashscan_url']}) (`PENDING`)  \n"
                "Awaiting separate Guardian `ScheduleSign` below."
            )
        else:
            dc[2].markdown(
                f"**Execution:** `0 HBAR moved`  \n{_render_rule_verdict_summary(dec)}"
            )

    # Guardian HITL Approval Queue
    pending_schedules = [
        c for c in local_cycles if c["state"] == "SCHEDULED" and c.get("schedule_result")
    ]
    st.divider()
    st.subheader(f"🔐 Guardian HITL Approval Queue ({len(pending_schedules)} Pending)")
    if not pending_schedules:
        st.caption(
            "No pending Hedera ScheduleCreate proposals in this session. Trigger "
            "**2️⃣ Tier-2 10 HBAR (REFER → Schedule)** in Live mode to queue one."
        )
    else:
        g_pin = st.text_input(
            "Guardian Co-Sign PIN",
            value="",
            type="password",
            placeholder="Enter Guardian PIN to sign ScheduleSign on Hedera Testnet",
            help="Authorizes the separate Guardian Vault ECDSA key to co-sign ScheduleSign.",
        )
        for cyc in pending_schedules:
            sched = cyc["schedule_result"]
            sched_id = sched["schedule_id"]
            with st.container(border=True):
                c1, c2 = st.columns([3, 1])
                findings_txt = "; ".join(f["detail"] for f in cyc["decision"]["findings"])
                c1.markdown(
                    f"**Schedule [`{sched_id}`]({sched['hashscan_url']})** "
                    f"(Cycle `{cyc['cycle_id']}`) · Vault Release: "
                    f"`{_fmt_hbar(cyc['proposal']['amount_in_base_units'])}`  \n"
                    f"Escalation: {findings_txt}"
                )
                if c2.button(
                    "✍️ Guardian Co-Sign",
                    key=f"sign_{sched_id}",
                    use_container_width=True,
                ):
                    with st.spinner(f"Signing Schedule {sched_id} and executing swap..."):
                        code, signed = _api_post(
                            f"/api/v1/schedules/{sched_id}/sign",
                            {"guardian_pin": g_pin},
                        )
                    if code == 200:
                        st.success(
                            f"Schedule `{sched_id}` co-signed & swap executed! "
                            f"[View Swap on HashScan]"
                            f"({signed['record']['swap_result']['hashscan_url']})"
                        )
                        st.rerun()
                    else:
                        st.error(f"HTTP {code}: {signed}")

    # Hydrated Cycle Decision Ledger + Formatted HCS-14 Stream
    total_cycles = len(local_cycles) + len(hcs_cycles)
    st.divider()
    tab_ledger, tab_hcs = st.tabs(
        [
            f"📜 Cycle Decision Ledger ({total_cycles})",
            "⛓️ Live On-Chain HCS-14 Consensus Stream (Mirror Node)",
        ]
    )

    with tab_ledger:
        if total_cycles == 0:
            st.info(
                "No cycles recorded yet on this topic. Run **1️⃣ Smart-DCA** above to create "
                "your first audited decision."
            )
        for cyc in local_cycles:
            dec = cyc["decision"]
            hcs = cyc.get("hcs_anchor") or {}
            seq = hcs.get("sequence_number")
            ts_str = _fmt_utc_from_hedera_ts(cyc.get("created_at"))
            header = (
                f"{_verdict_badge(dec['verdict'])} · `{cyc['cycle_id']}` · "
                f"{_fmt_hbar(cyc['proposal']['amount_in_base_units'])} · "
                f"State: `{cyc['state']}` · {ts_str} · HCS Seq #{seq or 'PENDING'}"
            )
            with st.expander(header):
                cols = st.columns(3)
                cols[0].markdown(
                    f"{_render_rule_verdict_summary(dec)}  \n"
                    f"**Mandate Hash:** `{str(cyc['mandate_hash'])[:16]}`"
                )
                cols[1].markdown(
                    f"{_tx_md('x402 Payment', cyc['x402_signal']['payment_tx_id'])}  \n"
                    f"**Regime:** `{cyc['x402_signal']['regime']}`"
                )
                swap_tx = (cyc.get("swap_result") or {}).get("tx_hash")
                sched_id = (cyc.get("schedule_result") or {}).get("schedule_id")
                sched_url = _hashscan_schedule_url(sched_id)
                sched_md = (
                    f"[`{sched_id}`]({sched_url})" if sched_id and sched_url else "`None`"
                )
                cols[2].markdown(f"{_tx_md('Swap Tx', swap_tx)}  \n**Schedule:** {sched_md}")
                if st.checkbox("Show raw JSON", key=f"raw_loc_{cyc['cycle_id']}"):
                    st.json(cyc)

        for item in hcs_cycles:
            ts_str = _fmt_utc_from_hedera_ts(item.get("consensus_timestamp_utc"))
            amt_str = _fmt_hbar(int(item.get("amount_in_base_units") or 0))
            verdict = str(item.get("verdict") or "UNKNOWN")
            seq = item.get("hcs_sequence_number")
            header = (
                f"{_verdict_badge(verdict)} · `{item['cycle_id']}` · {amt_str} · "
                f"State: `{item['state']}` · {ts_str} · HCS Seq #{seq} (Hydrated from Mirror)"
            )
            with st.expander(header):
                c1, c2, c3 = st.columns(3)
                prim = item.get("primary_rule")
                sec = [r for r in (item.get("rules") or []) if r != prim]
                rule_line = (
                    f"**Primary:** `{prim}`"
                    + (f" _(secondary: {', '.join(sec)})_" if sec else "")
                    if prim
                    else "All R1–R7 checks passed"
                )
                c1.markdown(
                    f"{rule_line}  \n"
                    f"**Mandate Hash:** `{item.get('mandate_hash', '—')}`  \n"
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
                c3.markdown(
                    f"{_tx_md('Swap Tx', item.get('swap_tx'))}  \n"
                    f"**Schedule:** {sched_md}  \n"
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
                    mhash = str(payload.get("mandate_hash", ""))[:16]
                    label = (
                        f"Seq #{seq} · 🪪 HCS-14 Identity Manifest · "
                        f"Mandate `{mhash}` · {ts_utc}"
                    )
                elif payload.get("event") == "GUARDIAN_SCHEDULE_EXECUTED":
                    label = (
                        f"Seq #{seq} · ✍️ Guardian Schedule Executed · "
                        f"`{payload.get('cycle_id')}` · {ts_utc}"
                    )
                else:
                    amt_txt = _fmt_hbar(int(payload.get("amount_in") or 0))
                    verdict_txt = _verdict_badge(str(payload.get("verdict") or "AUDIT"))
                    label = (
                        f"Seq #{seq} · {verdict_txt} · `{payload.get('cycle_id')}` · "
                        f"{amt_txt} · {ts_utc}"
                    )
                with st.expander(label):
                    summary_parts: list[str] = [f"**Consensus UTC:** `{ts_utc}`"]
                    if payload.get("mandate_hash"):
                        mhash_disp = str(payload["mandate_hash"])[:16]
                        summary_parts.append(f"**Mandate:** `{mhash_disp}`")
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
                    if links:
                        st.markdown(" · ".join(links))
                    if st.checkbox("Show raw HCS JSON", key=f"raw_hcs_msg_{seq}"):
                        st.json(payload)

    # Admin footer (PIN-gated HCS-14 publish tucked safely out of main judge flow)
    with st.expander("⚙️ Operator Utilities (PIN-Protected)", expanded=False):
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
                st.error(f"HTTP {code}: {res}")


if __name__ == "__main__":
    main()
