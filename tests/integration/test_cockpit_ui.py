"""Headless Streamlit AppTest UI tests for Dry-Run, timeout fallback, PIN gate, and HITL."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from sentinel_desk.agent.strategist import FakeDeFiStrategist
from sentinel_desk.api.app import create_app
from sentinel_desk.config import SentinelSettings
from sentinel_desk.domain.errors import InfrastructureUnavailableError

COCKPIT_PATH = str(Path(__file__).resolve().parents[2] / "ui" / "cockpit.py")


def _patch_httpx_to_testclient(client: TestClient) -> tuple[Any, Any]:
    """Route ui/cockpit.py httpx.get/post calls directly into FastAPI TestClient."""

    def _get(url: str, timeout: float = 20.0) -> Any:
        _ = timeout
        path = url.split("127.0.0.1:8000", 1)[-1]
        return client.get(path)

    def _post(url: str, json: dict[str, Any] | None = None, timeout: float = 70.0) -> Any:
        _ = timeout
        path = url.split("127.0.0.1:8000", 1)[-1]
        return client.post(path, json=json)

    return _get, _post


def test_cockpit_ui_timeout_fallback_renders_degraded_warning_and_deterministic_verdict(
    tmp_path: Path,
) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "ui_fallback.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
        demo_live_pin="secret-live-pin",
    )
    app = create_app(settings=settings)
    app.state.orchestrator.strategist = FakeDeFiStrategist(
        fail_with=InfrastructureUnavailableError(
            "Google ADK strategist (gemini-3.6-flash) failed: TimeoutError",
            dependency="llm_strategist",
        )
    )
    client = TestClient(app)
    get_fn, post_fn = _patch_httpx_to_testclient(client)

    with patch("httpx.get", side_effect=get_fn), patch("httpx.post", side_effect=post_fn):
        at = AppTest.from_file(COCKPIT_PATH, default_timeout=15)
        at.run()
        assert not at.exception

        # Click Start-Here Scenario 2 (Tier-2 10 HBAR REFER) in Dry-Run mode
        btn_s2 = next(b for b in at.button if "Tier-2 10 HBAR" in b.label)
        btn_s2.click().run()
        assert not at.exception

        # Amber degraded warning + deterministic REFER verdict + simulated queue card all appear
        warnings_text = "\n".join(w.value for w in at.warning)
        assert "Gemini strategist temporarily unavailable" in warnings_text
        info_text = "\n".join(i.value for i in at.info)
        assert "REFER" in info_text
        assert "R7_HITL_ESCALATION" in info_text
        assert "10.00 HBAR > 5.00 HBAR Tier-1 cap" in info_text
        # Simulated pending card has disabled Co-Sign button
        sim_btns = [b for b in at.button if "Co-Sign (Live + PIN)" in b.label]
        assert len(sim_btns) == 1
        assert sim_btns[0].disabled is True


def test_cockpit_ui_live_pin_gate_clears_stale_result_and_shows_403_banner(
    tmp_path: Path,
) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "ui_pin.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
        demo_live_pin="secret-live-pin",
        demo_guardian_pin="secret-guard-pin",
    )
    app = create_app(settings=settings)
    client = TestClient(app)
    get_fn, post_fn = _patch_httpx_to_testclient(client)

    with patch("httpx.get", side_effect=get_fn), patch("httpx.post", side_effect=post_fn):
        at = AppTest.from_file(COCKPIT_PATH, default_timeout=15)
        at.run()
        assert not at.exception

        # 1. Run Scenario 1 in Dry-Run first to populate last_result
        next(b for b in at.button if "Smart-DCA 2 HBAR" in b.label).click().run()
        assert "last_result" in at.session_state

        # 2. Switch radio to Live with empty PIN -> buttons disabled + warning shown!
        live_opt = next(o for o in at.radio[0].options if o.startswith("⚡"))
        at.radio[0].set_value(live_opt).run()
        btn_s1_locked = next(b for b in at.button if "Smart-DCA 2 HBAR" in b.label)
        assert btn_s1_locked.disabled is True
        assert any("Live Testnet Locked" in w.value for w in at.warning)

        # 2b. Enter wrong PIN -> unlocked button submits and 403 clears stale result!
        live_pin_input = next(t for t in at.text_input if "Operator Live PIN" in t.label)
        live_pin_input.set_value("wrong-pin").run()
        next(b for b in at.button if "Smart-DCA 2 HBAR" in b.label).click().run()
        assert not at.exception
        assert "last_result" not in at.session_state
        err_text = "\n".join(e.value for e in at.error)
        assert "Operator PIN" in err_text

        # 3. Enter valid Live PIN, trigger Tier-2 REFER, then co-sign with Guardian PIN!
        live_pin_input = next(t for t in at.text_input if "Operator Live PIN" in t.label)
        live_pin_input.set_value("secret-live-pin").run()
        next(b for b in at.button if "Tier-2 10 HBAR" in b.label).click().run()
        assert not at.exception
        assert "last_result" in at.session_state
        assert at.session_state["last_result"]["record"]["state"] == "SCHEDULED"

        # Guardian queue now displays live pending ScheduleCreate + Co-Sign button
        g_pin_input = next(t for t in at.text_input if "Guardian Co-Sign PIN" in t.label)
        g_pin_input.set_value("secret-guard-pin").run()
        sign_btn = next(b for b in at.button if b.label == "Guardian Co-Sign")
        sign_btn.click().run()
        assert not at.exception
        # Schedule is now executed and queue is back to 0 pending live schedules
        assert not any(b.label == "Guardian Co-Sign" for b in at.button)


def test_cockpit_ui_autonomous_cycle_and_strategist_dissent_escalation(tmp_path: Path) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "ui_judgment.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
    )
    client = TestClient(create_app(settings=settings))
    get_fn, post_fn = _patch_httpx_to_testclient(client)

    def page_text(at: AppTest) -> str:
        blocks = [*at.info, *at.success, *at.warning, *at.markdown, *at.caption]
        return "\n".join(str(b.value) for b in blocks)

    with patch("httpx.get", side_effect=get_fn), patch("httpx.post", side_effect=post_fn):
        at = AppTest.from_file(COCKPIT_PATH, default_timeout=15)
        at.run()
        assert not at.exception

        # 1. Autonomous cycle: no operator order is sent, the strategist proposes on its own.
        next(b for b in at.button if "Autonomous Cycle" in b.label).click().run()
        assert not at.exception
        assert "APPROVED" in page_text(at)
        assert "Strategist Dissent" not in page_text(at)

        # The measured price path behind the regime is visible, not only the volatility figure.
        assert "**Price Path:** range" in page_text(at)
        assert "drift `" in page_text(at)

        # A HOLD shows no quote, no execution cost, and no "swap ready" claim.
        at.text_input[0].set_value("hold")
        next(b for b in at.button if b.label == "Run Instruction").click().run()
        assert not at.exception
        hold_text = page_text(at)
        assert "`HOLD` (no trade)" in hold_text
        assert "No Trade This Cycle" in hold_text
        assert "Simulated Swap Ready" not in hold_text
        assert "Execution Cost" not in hold_text

        # 2. An operator order the strategist dissents from is escalated to the Guardian.
        at.text_input[0].set_value("dissent_order")
        next(b for b in at.button if b.label == "Run Instruction").click().run()
        assert not at.exception
        text = page_text(at)
        assert "REFER" in text
        assert "strategist dissented from the operator order" in text
        assert "Strategist Dissent (escalated to Guardian)" in text

        # 3. An order that cannot be placed at all holds; nothing is escalated.
        at.text_input[0].set_value("dissent_hold")
        next(b for b in at.button if b.label == "Run Instruction").click().run()
        assert not at.exception
        refused = page_text(at)
        assert "Strategist Dissent (order not placed)" in refused
        assert "escalated to Guardian" not in refused
        assert "No Trade This Cycle" in refused


def test_cockpit_ui_heartbeat_panel_arms_and_stops_with_operator_pin(tmp_path: Path) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "ui_heartbeat.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
        demo_live_pin="operator-pin",
        heartbeat_interval_seconds=900,
    )
    with TestClient(create_app(settings=settings)) as client:
        get_fn, post_fn = _patch_httpx_to_testclient(client)
        with patch("httpx.get", side_effect=get_fn), patch("httpx.post", side_effect=post_fn):
            at = AppTest.from_file(COCKPIT_PATH, default_timeout=15)
            at.run()
            assert not at.exception
            def heartbeat_heading() -> str:
                return next(m.value for m in at.markdown if "Autonomous Heartbeat" in m.value)

            # The state is a small chip beside the title, not an emoji inside the heading.
            assert "sd-status-off'>Stopped</span>" in heartbeat_heading()

            def click(label: str, pin: str) -> None:
                at.text_input(key="heartbeat_pin").set_value(pin)
                next(b for b in at.button if b.label == label).click().run()
                assert not at.exception

            # A wrong PIN arms nothing.
            click("Arm Heartbeat", "wrong")
            assert client.get("/api/v1/heartbeat").json()["running"] is False
            assert any("Operator PIN required" in e.value for e in at.error)

            click("Arm Heartbeat", "operator-pin")
            assert client.get("/api/v1/heartbeat").json()["running"] is True
            assert "sd-status-on'>Running</span>" in heartbeat_heading()
            next_tick = next(m.value for m in at.markdown if m.value.startswith("**Next Tick**"))
            assert "`#1`" in next_tick

            click("Stop & Delete Tick", "operator-pin")
            status = client.get("/api/v1/heartbeat").json()
            assert status["running"] is False
            assert status["pending_tick"] is None


def test_cockpit_ui_shows_holds_window_state_and_pool_facts_accurately(tmp_path: Path) -> None:
    """Regressions from an external test run of the public cockpit."""
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "ui_labels.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
        demo_live_pin="operator-pin",  # with a PIN configured the cockpit opens in Dry-Run
    )
    client = TestClient(create_app(settings=settings))
    get_fn, post_fn = _patch_httpx_to_testclient(client)

    def texts(at: AppTest) -> str:
        blocks = [*at.info, *at.success, *at.warning, *at.markdown, *at.caption]
        return "\n".join(str(b.value) for b in blocks)

    with patch("httpx.get", side_effect=get_fn), patch("httpx.post", side_effect=post_fn):
        at = AppTest.from_file(COCKPIT_PATH, default_timeout=15)
        at.run()
        assert not at.exception

        # Button labels describe the order; none promises a verdict that live state can change.
        labels = [b.label for b in at.button]
        assert not any("REFER → HITL" in label or "DECLINED R" in label for label in labels)
        assert any(s.value == "Start Here — Guided Demo Flow" for s in at.subheader)
        note = texts(at)
        assert "Outcomes follow live balances, the 24h window" in note
        # The note accounts for all four buttons, not three.
        assert "orders 1–3 produce" in note and "in 4 the strategist decides" in note
        assert any(str(m.delta).endswith("HBAR usable") for m in at.metric)

        # A simulated trade is not shown as two competing statuses.
        next(b for b in at.button if "Smart-DCA 2 HBAR" in b.label).click().run()
        assert not at.exception
        card = texts(at)
        assert "State: `SIMULATED`" in card
        assert "State: `PROPOSED`" not in card
        # The reserves and spot the thesis quotes are on the card to check against.
        assert "**Pool:** `75,353.07 HBAR` / `4,296,611.44 SAUCE` · spot `57.02 SAUCE/HBAR`" in card

        # A HOLD moved nothing: neither the card nor its ledger row calls it approved.
        at.text_input[0].set_value("hold")
        next(b for b in at.button if b.label == "Run Instruction").click().run()
        assert not at.exception
        hold_rows = [e.label for e in at.expander if "0.00 HBAR" in e.label]
        assert hold_rows
        assert all("HOLD (no trade)" in row and "APPROVED" not in row for row in hold_rows)


# Marks that carry meaning and are allowed anywhere in the cockpit: verdict colours, the
# neutral circle for HOLD, Dry-Run and Live, warnings, and the title shield.
_MEANINGFUL_MARKS = "🟢🟡🔴⚪🧪⚡⚠🛡"


def _decorative_marks(text: str) -> list[str]:
    return [
        ch
        for ch in text
        if (0x1F000 <= ord(ch) <= 0x1FAFF or 0x2600 <= ord(ch) <= 0x27BF or ch == "\u20e3")
        and ch not in _MEANINGFUL_MARKS
    ]


def test_cockpit_ui_uses_emoji_only_for_state_never_for_decoration(tmp_path: Path) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "ui_marks.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
        demo_live_pin="operator-pin",
    )
    client = TestClient(create_app(settings=settings))
    get_fn, post_fn = _patch_httpx_to_testclient(client)
    with patch("httpx.get", side_effect=get_fn), patch("httpx.post", side_effect=post_fn):
        at = AppTest.from_file(COCKPIT_PATH, default_timeout=15)
        at.run()
        assert not at.exception
        next(b for b in at.button if "Smart-DCA 2 HBAR" in b.label).click().run()
        assert not at.exception

        headings = [h.value for h in (*at.subheader, *at.title)]
        buttons = [b.label for b in at.button]
        expanders = [e.label for e in at.expander]
        for text in (*headings, *buttons, *expanders):
            assert _decorative_marks(text) == [], text

        # A button never carries a verdict colour: live state decides the outcome, not the label.
        assert not any(mark in label for label in buttons for mark in "🟢🟡🔴")
        assert [label for label in buttons if label[:2] in ("1.", "2.", "3.", "4.")] == [
            "1. Smart-DCA 2 HBAR · within Tier-1 cap",
            "2. Tier-2 10 HBAR · above Tier-1 cap",
            "3. Urgent Order · 500 bps slippage",
            "4. Autonomous Cycle — Strategist Decides Size, Slippage, or HOLD",
        ]


def test_cockpit_ui_waits_for_a_cold_api_and_explains_an_unreachable_one() -> None:
    """The public API scales to zero; its first response can take longer than a normal call."""
    seen: list[tuple[str, float]] = []

    def slow_then_down(url: str, timeout: float = 20.0) -> Any:
        seen.append((url.split("127.0.0.1:8000", 1)[-1], timeout))
        raise httpx.ReadTimeout("The read operation timed out")

    with patch("httpx.get", side_effect=slow_then_down):
        at = AppTest.from_file(COCKPIT_PATH, default_timeout=15)
        at.run()
        assert not at.exception

    # The first call of a visit gets a cold-start allowance well above a normal request.
    assert seen[0][0] == "/health/ready"
    assert seen[0][1] >= 60.0
    assert any("Cannot reach SentinelDesk API" in e.value for e in at.error)


def test_cockpit_ui_result_card_leads_with_the_verdict_and_gives_the_thesis_full_width(
    tmp_path: Path,
) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "ui_card.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
        demo_live_pin="operator-pin",
    )
    client = TestClient(create_app(settings=settings))
    get_fn, post_fn = _patch_httpx_to_testclient(client)
    with patch("httpx.get", side_effect=get_fn), patch("httpx.post", side_effect=post_fn):
        at = AppTest.from_file(COCKPIT_PATH, default_timeout=15)
        at.run()
        next(b for b in at.button if "Smart-DCA 2 HBAR" in b.label).click().run()
        assert not at.exception

        header = next(i.value for i in at.info if "Cycle `cyc-" in i.value)
        # Verdict first, cycle ID last.
        assert header.startswith("**🟢 APPROVED**")
        assert header.rstrip().endswith("`")
        assert header.index("APPROVED") < header.index("Cycle `cyc-")

        thesis = next(m.value for m in at.markdown if m.value.startswith("**Thesis:**"))
        # The thesis stands alone, not inside the proposal block, and is not italicised.
        assert "Expected / Min Out" not in thesis
        assert "*" not in thesis.removeprefix("**Thesis:**")

        proposal = next(m.value for m in at.markdown if "Expected / Min Out" in m.value)
        assert "Thesis" not in proposal
        # What was paid for the signal sits with the proposal; the signal block is the reading.
        assert "**Signal Paid:**" in proposal and "Blocky402 Settlement" in proposal
        signal = next(m.value for m in at.markdown if "Self-Hosted x402 Signal" in m.value)
        assert "Paid" not in signal and "Blocky402" not in signal
        # The cycle ID has a line of its own, so it never wraps as an orphan.
        assert header.splitlines()[-1].startswith("Cycle `cyc-")
        note = next(c.value for c in at.caption if "With budget available" in c.value)
        assert "`HIGH_VOL` or `THIN_LIQUIDITY`, order 1 is referred" in note
        footers = [c.value for c in at.caption]
        assert "In Live mode this trade settles on SaucerSwap V1." in footers

        # The three numbered scenarios share one button style; the autonomous cycle differs.
        kinds = {b.label[:2]: b.proto.type for b in at.button if b.label[:2] in ("1.", "2.", "3.")}
        assert set(kinds.values()) == {"primary"}


def test_cockpit_ui_formats_heartbeat_ticks_and_hold_records_in_hcs_stream(
    tmp_path: Path,
) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "ui_hcs_ticks.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
    )
    app = create_app(settings=settings)
    sample_msgs = [
        {
            "sequence_number": 17,
            "consensus_timestamp": "1796401000.000000000",
            "payload": {
                "p": "sentinel-desk-tick-v1",
                "tick": 2,
                "agent_uaid": settings.agent_uaid(),
                "execute_at": "2026-12-04T16:16:40+00:00",
            },
        },
        {
            "sequence_number": 16,
            "consensus_timestamp": "1796400100.000000000",
            "payload": {
                "p": "sentinel-desk-audit-v1",
                "cycle_id": "cyc-hb-hold-01",
                "verdict": "APPROVED",
                "state": "HOLD_RECORDED",
                "amount_in": 0,
                "mandate_hash": "f1afe5d587ab4889",
                "trigger": "0.0.11729023",
                "rules": [],
            },
        },
    ]

    async def fake_topic_messages(_topic_id: str, *, limit: int = 10):
        _ = limit
        return sample_msgs

    app.state.orchestrator.mirror_node.fetch_topic_messages = fake_topic_messages  # type: ignore[attr-defined]
    client = TestClient(app)
    get_fn, post_fn = _patch_httpx_to_testclient(client)

    with patch("httpx.get", side_effect=get_fn), patch("httpx.post", side_effect=post_fn):
        at = AppTest.from_file(COCKPIT_PATH, default_timeout=15)
        at.run()
        assert not at.exception

        labels = [e.label for e in at.expander]
        assert any("Seq #17 · Heartbeat Tick #2" in lbl for lbl in labels)
        assert not any("AUDIT · `None`" in lbl for lbl in labels)
        assert any("Seq #16 · ⚪ HOLD (no trade) · `cyc-hb-hold-01`" in lbl for lbl in labels)
        md_all = "\n".join(m.value for m in at.markdown)
        assert "https://hashscan.io/testnet/schedule/0.0.11729023" in md_all


def test_cockpit_ui_displays_clear_r6_threshold_and_simulated_structuring_stress_test(
    tmp_path: Path,
) -> None:
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "ui_r6_sim.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
        demo_live_pin="operator-pin",
    )
    client = TestClient(create_app(settings=settings))
    get_fn, post_fn = _patch_httpx_to_testclient(client)

    with patch("httpx.get", side_effect=get_fn), patch("httpx.post", side_effect=post_fn):
        at = AppTest.from_file(COCKPIT_PATH, default_timeout=15)
        at.run()
        assert not at.exception

        md_all = "\n".join(m.value for m in at.markdown)
        assert "Anti-structuring: ≥ 3 sub-threshold trades (≤ 5.00 HBAR) within 24h" in md_all
        assert "`sum > 10.00 HBAR (2× Tier-1)`" in md_all

        sim_btn = next(b for b in at.button if "Simulated Split Structuring" in b.label)
        assert not sim_btn.disabled
        sim_btn.click().run()
        assert not at.exception

        header = next(i.value for i in at.info if "Cycle `cyc-" in i.value)
        assert "DECLINED" in header
        assert "R6_POSSIBLE_STRUCTURING" in header
        assert any("Simulated 24h history" in c.value for c in at.caption)


def test_cockpit_ui_refreshes_result_card_after_guardian_cosign_and_deduplicates_r7(
    tmp_path: Path,
) -> None:
    from ui.cockpit import _render_rule_verdict_summary

    # Deduplication check: duplicate R7 findings (size + HIGH_VOL) appear once in secondary list
    summary = _render_rule_verdict_summary(
        {
            "verdict": "DECLINED",
            "primary_rule": "R5_ROLLING_WINDOW_CAP",
            "findings": [
                {"rule_id": "R5_ROLLING_WINDOW_CAP", "detail": "cap"},
                {"rule_id": "R7_HITL_ESCALATION", "detail": "size"},
                {"rule_id": "R7_HITL_ESCALATION", "detail": "HIGH_VOL"},
            ],
        },
        proposal={"amount_in_base_units": 2_000_000_000, "max_slippage_bps": 100},
        mandate={
            "max_slippage_bps": 150,
            "hard_per_trade_limit_base_units": 2_500_000_000,
            "rolling_window_limit_base_units": 5_000_000_000,
            "auto_approve_limit_base_units": 500_000_000,
        },
    )
    assert summary.count("R7_HITL_ESCALATION") == 1

    # End-to-end live co-sign check: result card updates from SCHEDULED to SCHEDULE_EXECUTED
    settings = SentinelSettings(
        hedera_network="mock",
        llm_mode="fake",
        db_path=str(tmp_path / "ui_cosign_refresh.sqlite3"),
        signal_oracle_url="http://testserver/x402/signal",
        demo_guardian_pin="guard-pin",
    )
    client = TestClient(create_app(settings=settings))
    get_fn, post_fn = _patch_httpx_to_testclient(client)

    with patch("httpx.get", side_effect=get_fn), patch("httpx.post", side_effect=post_fn):
        at = AppTest.from_file(COCKPIT_PATH, default_timeout=15)
        at.run()
        assert not at.exception

        next(b for b in at.button if "Tier-2 10 HBAR" in b.label).click().run()
        assert not at.exception
        pre_header = next(i.value for i in at.info if "Cycle `cyc-" in i.value)
        assert "State: `SCHEDULED`" in pre_header

        pin_box = next(t for t in at.text_input if "Guardian Co-Sign PIN" in t.label)
        pin_box.set_value("guard-pin").run()
        next(b for b in at.button if b.label == "Guardian Co-Sign").click().run()
        assert not at.exception

        post_header = next(i.value for i in at.info if "Cycle `cyc-" in i.value)
        assert "State: `SCHEDULE_EXECUTED`" in post_header
        assert any("Guardian Co-Signed" in c.value for c in at.caption)
