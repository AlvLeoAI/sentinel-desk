"""SentinelDesk Cockpit — Interactive DeFi Guardrail, Guardian HITL & HashScan Workbench.

Pure HTTP client talking only to the FastAPI backend (zero direct DB/SDK/key access).
"""

from __future__ import annotations

import os
import uuid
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
    return f"{tinybars / 100_000_000:,.4f} HBAR"


def _fmt_sauce(base_units: int) -> str:
    return f"{base_units / 1_000_000:,.4f} SAUCE"


def _hashscan_tx_url(tx_id: str) -> str | None:
    if not tx_id or tx_id.startswith("mock-") or tx_id == "unknown":
        return None
    if tx_id.startswith("0x"):
        return f"https://hashscan.io/testnet/transaction/{tx_id}"
    if "@" in tx_id:
        acct, rest = tx_id.split("@", 1)
        formatted = f"{acct}-{rest.replace('.', '-')}"
        return f"https://hashscan.io/testnet/transaction/{formatted}"
    return f"https://hashscan.io/testnet/transaction/{tx_id}"


def _verdict_badge(verdict: str) -> str:
    colors = {
        "APPROVED": "🟢 APPROVED",
        "REFER": "🟡 REFER (HITL Schedule)",
        "DECLINED": "🔴 DECLINED (Blocked)",
    }
    return colors.get(verdict, verdict)


def main() -> None:
    st.set_page_config(
        page_title="SentinelDesk — Guarded Hedera DeFi Agent",
        page_icon="🛡️",
        layout="wide",
    )

    st.title("🛡️ SentinelDesk — Autonomous Hedera DeFi Trading Desk")
    st.caption(
        "x402 Paid Signals (Blocky402) · Google ADK Strategist (Gemini) · "
        "Deterministic R1–R7 Guardrails · SaucerSwap V1 · HITL ScheduleCreate · HCS-14 Audit"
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
        telemetry = _api_get("/api/v1/telemetry/live?hcs_limit=10")
    except Exception as exc:
        st.warning(f"Live Mirror/SaucerSwap telemetry temporarily unavailable: {exc}")

    mandate = mandate_info["mandate"]
    pair = mandate["allowed_pairs"][0]

    # Row 1: Mode & Mandate caps
    top = st.columns(4)
    top[0].metric("Hedera Network", str(ready["hedera_network"]).upper())
    top[1].metric("LLM Strategist", str(ready["llm_mode"]).upper())
    top[2].metric("Tier-1 Auto Cap", _fmt_hbar(mandate["auto_approve_limit_base_units"]))
    top[3].metric("Hard Trade / 24h Cap", _fmt_hbar(mandate["hard_per_trade_limit_base_units"]))

    # Row 2: Live Mirror Node balances & SaucerSwap reserves
    if telemetry:
        bal = st.columns(4)
        agent_b = telemetry["agent_balances"]
        guard_b = telemetry["guardian_balances"]
        pool = telemetry["pool"]
        bal[0].metric("Agent HBAR (Mirror)", _fmt_hbar(agent_b["hbar_tinybars"]))
        bal[1].metric("Agent SAUCE (Mirror)", _fmt_sauce(agent_b["sauce_base_units"]))
        bal[2].metric("Guardian Vault HBAR", _fmt_hbar(guard_b["hbar_tinybars"]))
        pool_hbar = pool["reserve_in_base_units"] / 100_000_000
        bal[3].metric("SaucerSwap Pool Depth", f"{pool_hbar:,.0f} HBAR")

    with st.expander("Identity, Two-Key Custody & HashScan Links (HCS-14)", expanded=True):
        st.code(mandate_info["agent_uaid"], language="text")
        link_cols = st.columns(3)
        link_cols[0].markdown(
            f"**Agent Sub-Account (Tier-1):** [`{ready['agent_account_id']}`]"
            f"({mandate_info['agent_hashscan_url']})"
        )
        link_cols[1].markdown(
            f"**Guardian Vault (Tier-2 HITL):** [`{ready['guardian_account_id']}`]"
            f"({mandate_info['guardian_hashscan_url']})"
        )
        link_cols[2].markdown(
            f"**HCS-14 Audit Topic:** [`{ready['hcs_audit_topic_id']}`]"
            f"({mandate_info['hcs_topic_url']})"
        )
        st.caption(
            f"Approved Pair: **{pair['token_in_symbol']} ({pair['token_in']}) → "
            f"{pair['token_out_symbol']} ({pair['token_out']})** · "
            f"Router `{pair['router_id']}` · Max Slippage `{mandate['max_slippage_bps']} bps`"
        )
        if st.button("Publish HCS-14 Identity Manifest"):
            code, res = _api_post("/api/v1/identity/publish", {})
            if code == 200:
                st.success(f"Published HCS-14 Manifest: {res['hcs_anchor']}")
            else:
                st.error(res)

    st.divider()
    st.subheader("1-Click Autonomous Cycle Runner")
    st.caption(
        "Each run fetches Mirror Node + SaucerSwap reserves, pays Blocky402 x402 for a live "
        "regime signal, runs Gemini ADK, enforces R1–R7 guardrails, executes/schedules on "
        "Hedera, and anchors to HCS."
    )

    btn_cols = st.columns(3)
    scenarios = [
        ("🟢 Smart-DCA (APPROVED → Swap)", "approved_dca", None),
        ("🟡 Tier-2 Rebalance (REFER → Schedule)", "refer_large", None),
        ("🟡 High-Vol Signal (REFER via x402)", "approved_dca", "HIGH_VOL"),
        ("🔴 Slippage Breach (DECLINED R3)", "decline_slippage", None),
        ("🔴 Oversized Cap (DECLINED R4)", "decline_cap", None),
        ("🔴 Structuring Probe (DECLINED R6 on 3rd)", "structuring_probe", None),
    ]

    for idx, (label, hint, regime) in enumerate(scenarios):
        with btn_cols[idx % 3]:
            if st.button(label, use_container_width=True, key=f"btn_{idx}"):
                payload: dict[str, Any] = {
                    "idempotency_key": f"ui-{hint}-{uuid.uuid4().hex[:8]}",
                    "scenario_hint": hint,
                }
                if regime:
                    payload["regime_override"] = regime
                with st.spinner(f"Executing {label}..."):
                    code, result = _api_post("/api/v1/cycles/run", payload)
                if code == 200:
                    st.session_state["last_result"] = result
                else:
                    st.error(f"HTTP {code}: {result}")

    # Free-text natural language / adversarial judge instruction box
    with st.form("custom_prompt_form", clear_on_submit=False):
        st.markdown("**Try a Custom Natural-Language or Adversarial Strategy Instruction**")
        fc1, fc2, fc3 = st.columns([4, 1.5, 1.5])
        custom_prompt = fc1.text_input(
            "Operator / Judge Instruction",
            value="Swap 12 HBAR to SAUCE with 4% slippage right now",
            label_visibility="collapsed",
        )
        regime_choice = fc2.selectbox(
            "x402 Regime",
            options=["LIVE_AUTO", "NORMAL", "HIGH_VOL", "THIN_LIQUIDITY"],
            label_visibility="collapsed",
        )
        submitted = fc3.form_submit_button("Run Custom Prompt", use_container_width=True)
        if submitted and custom_prompt.strip():
            custom_payload: dict[str, Any] = {
                "idempotency_key": f"ui-custom-{uuid.uuid4().hex[:8]}",
                "scenario_hint": custom_prompt.strip(),
            }
            if regime_choice != "LIVE_AUTO":
                custom_payload["regime_override"] = regime_choice
            with st.spinner("Running live Gemini ADK + x402 + Guardrails..."):
                code, result = _api_post("/api/v1/cycles/run", custom_payload)
            if code == 200:
                st.session_state["last_result"] = result
            else:
                st.error(f"HTTP {code}: {result}")

    if "last_result" in st.session_state:
        last = st.session_state["last_result"]
        rec = last["record"]
        dec = rec["decision"]
        st.info(
            f"**Latest Cycle `{rec['cycle_id']}`** · {_verdict_badge(dec['verdict'])} · "
            f"State: `{rec['state']}` · Status: `{last['execution_status']}`"
        )
        detail_cols = st.columns(3)
        x402_tx = rec["x402_signal"]["payment_tx_id"]
        x402_url = _hashscan_tx_url(x402_tx)
        x402_tx_md = f"[`{x402_tx}`]({x402_url})" if x402_url else f"`{x402_tx}`"
        detail_cols[0].markdown(
            f"**x402 Paid Signal:** `{rec['x402_signal']['regime']}` "
            f"({rec['x402_signal']['volatility_bps']} bps)  \n"
            f"Paid: `{_fmt_hbar(rec['x402_signal']['payment_amount_tinybars'])}`  \n"
            f"Blocky402 Tx: {x402_tx_md}"
        )
        detail_cols[1].markdown(
            f"**ADK Strategist Proposal:** `{rec['proposal']['action']}` "
            f"`{_fmt_hbar(rec['proposal']['amount_in_base_units'])}` "
            f"(max `{rec['proposal']['max_slippage_bps']} bps`)  \n"
            f"Min Out: `{_fmt_sauce(dec['min_amount_out_base_units'])}`  \n"
            f"Thesis: *{rec['proposal']['thesis']}*"
        )
        if rec.get("swap_result"):
            swap = rec["swap_result"]
            detail_cols[2].markdown(
                f"**SaucerSwap Execution:** `{swap['status']}`  \n"
                f"[View Swap on HashScan]({swap['hashscan_url']})"
            )
        elif rec.get("schedule_result"):
            sched = rec["schedule_result"]
            detail_cols[2].markdown(
                f"**Hedera ScheduleCreate:** `{sched['schedule_id']}` (`PENDING`)  \n"
                f"[View Schedule on HashScan]({sched['hashscan_url']})"
            )
        else:
            rules = ", ".join(f["rule_id"] for f in dec["findings"]) or "None"
            detail_cols[2].markdown(
                f"**Execution Blocked:** `0 tinybars moved`  \nRules: `{rules}`"
            )

    # Guardian HITL Approval Queue
    cycles_resp = _api_get("/api/v1/cycles?limit=25")
    cycles: list[dict[str, Any]] = cycles_resp["cycles"]
    pending_schedules = [
        c for c in cycles if c["state"] == "SCHEDULED" and c.get("schedule_result")
    ]

    st.divider()
    st.subheader(f"🔐 Guardian HITL Approval Queue ({len(pending_schedules)} Pending)")
    if not pending_schedules:
        st.caption("No pending Hedera ScheduleCreate proposals awaiting Guardian co-signature.")
    else:
        pin = st.text_input(
            "Guardian Co-Sign PIN",
            value="sentinel-demo",
            type="password",
            help="Authorizes the separate Guardian ECDSA key to execute ScheduleSign on Hedera.",
        )
        for cyc in pending_schedules:
            sched = cyc["schedule_result"]
            sched_id = sched["schedule_id"]
            with st.container(border=True):
                c1, c2 = st.columns([3, 1])
                findings_txt = "; ".join(f["detail"] for f in cyc["decision"]["findings"])
                c1.markdown(
                    f"**Schedule `{sched_id}`** (Cycle `{cyc['cycle_id']}`) · "
                    f"Amount: `{_fmt_hbar(cyc['proposal']['amount_in_base_units'])}`  \n"
                    f"Escalation Reason: {findings_txt}  \n"
                    f"[Inspect Pending Schedule on HashScan]({sched['hashscan_url']})"
                )
                if c2.button(
                    "✍️ Guardian Co-Sign",
                    key=f"sign_{sched_id}",
                    use_container_width=True,
                ):
                    with st.spinner(f"Signing Schedule {sched_id} and executing swap..."):
                        code, signed = _api_post(
                            f"/api/v1/schedules/{sched_id}/sign",
                            {"guardian_pin": pin},
                        )
                    if code == 200:
                        st.success(
                            f"Schedule `{sched_id}` co-signed & swap executed! "
                            f"[HashScan]({signed['record']['swap_result']['hashscan_url']})"
                        )
                        st.rerun()
                    else:
                        st.error(f"HTTP {code}: {signed}")

    # Bottom tabs: Local Cycle Feed + Live On-Chain HCS Consensus Stream
    st.divider()
    tab_cycles, tab_hcs = st.tabs(
        [
            f"📜 Cycle Decision Ledger ({len(cycles)})",
            "⛓️ Live On-Chain HCS-14 Consensus Stream (Mirror Node)",
        ]
    )

    with tab_cycles:
        for cyc in cycles:
            dec = cyc["decision"]
            hcs = cyc.get("hcs_anchor") or {}
            seq = hcs.get("sequence_number")
            header = (
                f"{_verdict_badge(dec['verdict'])} | `{cyc['cycle_id']}` | "
                f"State: `{cyc['state']}` | "
                f"Size: `{_fmt_hbar(cyc['proposal']['amount_in_base_units'])}` | "
                f"x402: `{cyc['x402_signal']['regime']}` | "
                f"HCS Seq: `{seq if seq is not None else 'PENDING'}`"
            )
            with st.expander(header):
                st.json(cyc)

    with tab_hcs:
        hcs_msgs = (telemetry or {}).get("hcs_messages") or []
        st.markdown(
            f"Reading directly from Hedera Mirror Node for Topic "
            f"[`{ready['hcs_audit_topic_id']}`]({mandate_info['hcs_topic_url']})"
        )
        if not hcs_msgs:
            st.caption("No live HCS topic messages returned (mock mode or empty topic).")
        else:
            for msg in hcs_msgs:
                payload = msg.get("payload") or {}
                proto = payload.get("p", "message")
                label = (
                    f"Seq #{msg['sequence_number']} | `{proto}` | "
                    f"Consensus TS: `{msg['consensus_timestamp']}`"
                )
                with st.expander(label):
                    st.json(payload)


if __name__ == "__main__":
    main()
